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
from apps.feed.models import DailyWatchSession
from apps.interactions.models import Collection, SavedClip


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
        "title": "Surah Ad-Duha: When Allah Comforts the Heart",
        "caption": "Your Lord has not taken leave of you, nor has He detested you. Morning light always follows the quiet night.",
        "scholar_name": "Dr. Omar Farooq",
        "institute_name": "Al-Azhar University",
        "filter_key": "quran",
        "category_label": "Tafsir",
        "is_popular_this_week": True,
        "duration_seconds": 90,
        "views_count": 416_000,
        "likes_count": 41_500,
        "saves_count": 64_200,
        "poster_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDsM9S0uRTo2joSjaXYgdDw4tUHtQFud_LDSzagLOeW-w8noX46q6F4Y5cefYIVqCvHG7sWGhThvUdA7GBr1_-hNWlgFNmoLUFKT7ASfXMIcMMT5Quhd1BxPHUa-PKBGamzM24ACG-fEefc8_DP0RGq2rirMeLxWh0jL1qw8VKnMBnqy7OHEhZ3uiK6i1s4tRqrgJ_0n-apMSkc-BNeLpDUxKs63edr0Z8gHl_xKXI",
        "video_url": "/videos/feed1.mp4",
        "hours_ago": 2,
    },
    {
        "title": "3 Morning Duas That Guard the Day",
        "caption": "Begin your dawn with three authentic prophetic supplications that bring protection and serenity.",
        "scholar_name": "Ustadh Bilal Ismail",
        "institute_name": "AlKauthar Institute",
        "filter_key": "duas",
        "category_label": "Adhkar",
        "is_popular_this_week": True,
        "duration_seconds": 90,
        "views_count": 289_000,
        "likes_count": 32_000,
        "saves_count": 45_100,
        "poster_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuAKLo9zu5AC9_KblXpuY_u5c1r8aCxY5W7eMtop1cSpl91muIYPVRr6z-nVkVhdDJBcA5VbrmwOY3r41ft4zSmgmyjcK21EfSXbaBrTbTPiPsfTi_gggg6YuzVe0ABStyNuF6P4tfr7oONtRqfnD-yYYj3dyKtoY803zG0-dy7DsYOjh11u2MrbpzHWBUo2D7i0mQzFZnpDEc-aKRt4gDIN2ZDKFZBdV3g3T35phWI",
        "video_url": "/videos/feed4.mp4",
        "hours_ago": 5,
    },
    {
        "title": "The Medicine of Silence & Presence",
        "caption": "Quiet reflection guards the tongue and polishes the heart from the distractions of the world.",
        "scholar_name": "Shaykha Zainab Al-Ansari",
        "institute_name": "Rabata",
        "filter_key": "tazkiyah",
        "category_label": "Tazkiyah",
        "is_popular_this_week": True,
        "duration_seconds": 85,
        "views_count": 194_000,
        "likes_count": 24_800,
        "saves_count": 38_400,
        "poster_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDgo8ix6EN9WiHTmKjgIHeF3f1bjppy8RuVoq6gPj-GlWLfHZU58KF_wW7WNUxYcdrIWb4hoahWGDeD4lOqx1jDYeyYHkTUWxHSyj1vKEKJH7B8GRDkPBFJ5nHzqrlWWmoMMhp80Et2VSDBlsOZuGhI2WNZCwENyLNlF7QMUTJjs83igOlPLbCqsqm00gOyQCCzG3L7NEvF4x7s4dRRhxYLgmnGe33UE8H7dQ5cgRA",
        "video_url": "/videos/feed3.mp4",
        "hours_ago": 9,
    },
    {
        "title": "Patience in Trials & Ease After Hardship",
        "caption": "Verily, with every difficulty comes relief. Trust Allah's timing when the night feels long.",
        "scholar_name": "Mufti Tariq Al-Khatib",
        "institute_name": "Barakah Sanctuary",
        "filter_key": "akhlaq",
        "category_label": "Sabr",
        "is_popular_this_week": True,
        "duration_seconds": 90,
        "views_count": 172_000,
        "likes_count": 21_400,
        "saves_count": 35_900,
        "poster_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuAI9kENB84xEPdlaxrY3MkzVSBXeguQcSyHyJgtoTS3AYUulcLbUFCzLkr7AosSX49cziwpvY7To35u7-YUmnUfCVJsWYGOSxEm8w-Qb97QddkeJbCtT6OZrNPpHZpWXvdEKIYFpHFTVZh-5CIfdkpPh30y9tmhqIXDPllvsfouOEZAA7NimhFu3AATA0TsrJ5WiI42N0HPXP6vgVOwWcVhrTRy7Pla6YNuuEIvzlU",
        "video_url": "/videos/feedb2.mp4",
        "hours_ago": 12,
    },
    {
        "title": "Mercy at Home: The Prophetic Way",
        "caption": "How the Messenger of Allah ﷺ brought warmth, kindness, and gentle presence to his household.",
        "scholar_name": "Ustadha Maryam Noor",
        "institute_name": "Yaqeen Institute",
        "filter_key": "seerah",
        "category_label": "Family",
        "is_popular_this_week": True,
        "duration_seconds": 88,
        "views_count": 148_000,
        "likes_count": 19_200,
        "saves_count": 32_100,
        "poster_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDbnxFTlk1hwygGyvtQ4QnfKxZyGdMP-8BlLisYQGbRDYmHwDxR-_U1FdOv5tkIPDupXO_Dzd_fTNpwrmZynXxLyCiVbwi6G7CT0WucAQtD3gKEZADfI5Fu9aH9UXf3HzEShEk4Ce2G9Fcmb_p4SNqfgqLDmPIx2go29pzIbHW8ZOG7KV7wRMNvv9GcFWW3jvZDdhe3NOqV0ju97g_VzvkaFjzC2esQRrTTYsVFQwQ",
        "video_url": "/videos/feed5.mp4",
        "hours_ago": 15,
    },
    {
        "title": "Surah Al-Inshirah: Ease Within Every Trial",
        "caption": "Did We not expand for you your breast and remove from you your burden?",
        "scholar_name": "Dr. Omar Farooq",
        "institute_name": "Al-Azhar University",
        "filter_key": "quran",
        "category_label": "Tafsir",
        "is_popular_this_week": True,
        "duration_seconds": 80,
        "views_count": 131_000,
        "likes_count": 17_600,
        "saves_count": 29_800,
        "poster_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDXigCQcHvsZ1RtGVRueU7xE32P82qYLEq8_GTuxl3qBP0xcgTQQ80Z-LCL4v1lSj0edhUaYY9VLzwWQoxigut3bnpRIjLcIJ0hVAGRA6bmPlfEkmpkK9G9A940eIvBRQ2n2alrIYYGLJB3BJ4BYE-prtfn--ItUR0g0mXTucCH3LvFVR3iNsbae8GP8hCNLIL86cWFxReqTW5wQ5-sTSDr9r-3sZ0PkLz725r6Jjo",
        "video_url": "/videos/feed1.mp4",
        "hours_ago": 20,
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
        # 1. Primary User & Superuser Account: al.mashood017@gmail.com (+ alias almashood017@gmail.com)
        mashood, created_mashood = User.objects.get_or_create(
            email="al.mashood017@gmail.com",
            defaults={
                "username": "almashood",
                "full_name": "Al-Mashood",
                "country_code": "NG",
                "role": User.Role.SCHOLAR,
                "is_staff": True,
                "is_superuser": True,
                "is_verified_creator": True,
                "is_email_verified": True,
                "badge_title": "Verified Creator",
                "specialty": "Quran & Daily Reminders",
                "institution": "Barakah Sanctuary",
                "bio": "Curating verified Islamic short reminders, Fajr reflections, and timeless Quranic wisdom.",
                "avatar_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuDTjBYUNCtw6WFjawNCFE3YA3Vc-TqmysjuMM4ewsZVd_5ERBfPb4_8KGyeo4X_oeGpuIUGfjkJeqdNy6y5txGanG6eTcLYmK3EUzGEo_pWOuw9-sEJeUDzs1hC6JxA6g171cBYo8YCU88GkA41M4LkkeF3xVXGCwBW6q6eHQqogo8qtKy9fXVW0pkWkZ2BRprBgQungDCiaIgpP4VLOYdsGmC3V9GcmUV5dKDNmGI",
                "followers_count": 0,
                "following_count": 0,
                "uploads_count": 0,
                "barakah_views_count": 0,
                "onboarding_completed": True,
                "selected_topic_slugs": ["quran", "prayer", "seerah", "character", "duas"],
            },
        )
        if created_mashood:
            mashood.set_password("BarakahMashood123!")
            mashood.save()

        # Reassign all existing clips, collections, and saved clips to al.mashood017@gmail.com and delete seeded/ghost dummy users
        Clip.objects.exclude(creator=mashood).update(creator=mashood)
        Collection.objects.exclude(owner=mashood).delete()
        SavedClip.objects.exclude(user=mashood).delete()
        deleted_users_count, _ = (
            User.objects.filter(
                email__in=[
                    "admin@barakah.app",
                    "tariq@barakah.app",
                    "omar.farooq@barakah.app",
                ]
            )
            | User.objects.filter(email__endswith="@scholars.barakah.app")
        ).delete()
        if deleted_users_count:
            self.stdout.write(
                self.style.WARNING(
                    f"Removed {deleted_users_count} seeded dummy user record(s)."
                )
            )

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

        # 5. Seed Primary Home Feed Reels & Library Catalog under al.mashood017@gmail.com
        now = timezone.now()
        HOME_FEED_REELS_SEED = [
            {
                "title": "Fajr Sunnah: Better Than the World",
                "caption": "The two sunnah rak'ahs before Fajr are better than the entire world and everything within it. Start your morning with quiet contemplation.",
                "scholar_name": "Sh. Omar Sulaiman",
                "institute_name": "Yaqeen Institute",
                "filter_key": "prayer",
                "category_label": "Prayer • Fajr",
                "arabic_ayah": "وَالصُّبْحِ إِذَا تَنَفَّسَ",
                "quran_reference": "At-Takwir 81:18",
                "topic_tags": ["#Prayer", "#PeaceOfMind", "#FajrReflection"],
                "is_popular_this_week": True,
                "duration_seconds": 30,
                "views_count": 820_000,
                "likes_count": 18_400,
                "comments_count": 128,
                "saves_count": 4_200,
                "reshares_count": 940,
                "poster_url": IMG_FAJR,
                "video_url": "/videos/feed1.mp4",
                "hours_ago": 1,
            },
            {
                "title": "The Secret to Khushu",
                "caption": "The Secret to Khushu: Presence in salah begins the moment you pause your worldly tasks to answer the Adhan.",
                "scholar_name": "Ustadh Bilal Ismail",
                "institute_name": "AlKauthar Institute",
                "filter_key": "prayer",
                "category_label": "Prayer • Focus",
                "arabic_ayah": "قَدْ أَفْلَحَ الْمُؤْمِنُونَ الَّذِينَ هُمْ فِي صَلَاتِهِمْ خَاشِعُونَ",
                "quran_reference": "Al-Mu'minun 23:1-2",
                "topic_tags": ["#Prayer", "#Khushu", "#Salah"],
                "is_popular_this_week": True,
                "duration_seconds": 45,
                "views_count": 740_000,
                "likes_count": 12_100,
                "comments_count": 94,
                "saves_count": 3_800,
                "reshares_count": 620,
                "poster_url": IMG_KHUSHU,
                "video_url": "/videos/feedb2.mp4",
                "hours_ago": 4,
            },
            {
                "title": "Why Trials are Blessings",
                "caption": "Why Trials are Blessings: Every test from Allah carries a hidden gift of closeness to Him. Look for the mercy inside the difficulty.",
                "scholar_name": "Dr. Haifaa Younis",
                "institute_name": "Jannah Institute",
                "filter_key": "akhlaq",
                "category_label": "Spiritual Growth",
                "arabic_ayah": "فَإِنَّ مَعَ الْعُسْرِ يُسْرًا",
                "quran_reference": "Ash-Sharh 94:5",
                "topic_tags": ["#Character", "#Patience", "#Tazkiyah"],
                "is_popular_this_week": True,
                "duration_seconds": 60,
                "views_count": 1_250_000,
                "likes_count": 21_700,
                "comments_count": 164,
                "saves_count": 6_100,
                "reshares_count": 1_340,
                "poster_url": IMG_TRIALS,
                "video_url": "/videos/feed3.mp4",
                "hours_ago": 7,
            },
            {
                "title": "Living with Gratitude",
                "caption": "Living with Gratitude: When you thank Allah for the small blessings in your morning, He opens doors you never imagined.",
                "scholar_name": "Mufti Menk",
                "institute_name": "Sacred Footsteps",
                "filter_key": "duas",
                "category_label": "Daily Sunnah",
                "arabic_ayah": "لَئِن شَكَرْتُمْ لَأَزِيدَنَّكُمْ",
                "quran_reference": "Ibrahim 14:7",
                "topic_tags": ["#Duas", "#Gratitude", "#DailySunnah"],
                "is_popular_this_week": True,
                "duration_seconds": 40,
                "views_count": 980_000,
                "likes_count": 15_900,
                "comments_count": 112,
                "saves_count": 4_900,
                "reshares_count": 880,
                "poster_url": IMG_GRATITUDE,
                "video_url": "/videos/feed4.mp4",
                "hours_ago": 10,
            },
            {
                "title": "Repentance and Hope",
                "caption": "Repentance and Hope: No matter how far you feel you have drifted, one sincere return to Allah erases the distance.",
                "scholar_name": "Ustadh Nouman Ali Khan",
                "institute_name": "Bayyinah Institute",
                "filter_key": "quran",
                "category_label": "Quran & Tadabbur",
                "arabic_ayah": "أَلَا بِذِكْرِ اللَّهِ تَطْمَئِنُّ الْقُلُوبُ",
                "quran_reference": "Ar-Ra'd 13:28",
                "topic_tags": ["#Quran", "#Tadabbur", "#Repentance"],
                "is_popular_this_week": True,
                "duration_seconds": 55,
                "views_count": 1_420_000,
                "likes_count": 24_300,
                "comments_count": 195,
                "saves_count": 7_400,
                "reshares_count": 1_750,
                "poster_url": "https://lh3.googleusercontent.com/aida-public/AB6AXuD6mjZVbC7_DAZ9nO3BIIATO0baBk8XTPyxJP2vvhS9rS7zY-OftYdaX9jrooE_RobQLSSqxL6j5g8hvgUDPz3XkMQuY5noP5CVIqzy0_lnSrb7o664d0ZUFhFrYLMyjcJx9R_0ttxqrNdUmiTAy8LhaWiWYZdnhjO0h86ixc-kb14Spl75gGYMBMHAF4ffSAOLZezSP9TXcKTrmRk8hm3rP_1XRE7IbHCHfjP-ksk",
                "video_url": "/videos/feed5.mp4",
                "hours_ago": 13,
            },
        ]

        all_seed_items = HOME_FEED_REELS_SEED + LIBRARY_CLIPS_SEED
        for item in all_seed_items:
            raw_vid = item["video_url"]
            backend_media_url = (
                raw_vid.replace("/videos/", "/media/videos/")
                if raw_vid.startswith("/videos/")
                else raw_vid
            )
            clip_obj, _ = Clip.objects.update_or_create(
                title=item["title"],
                defaults={
                    "creator": mashood,
                    "format": Clip.FormatChoices.REEL,
                    "caption": item["caption"],
                    "scholar_name": item["scholar_name"],
                    "institute_name": item["institute_name"],
                    "filter_key": item["filter_key"],
                    "category_label": item["category_label"],
                    "arabic_ayah": item.get("arabic_ayah", ""),
                    "quran_reference": item.get("quran_reference", ""),
                    "topic_tags": item.get("topic_tags", [f"#{item['filter_key'].capitalize()}"]),
                    "is_popular_this_week": item["is_popular_this_week"],
                    "duration_seconds": min(item["duration_seconds"], 120),
                    "views_count": item["views_count"],
                    "likes_count": item["likes_count"],
                    "comments_count": item.get("comments_count", 0),
                    "saves_count": item["saves_count"],
                    "reshares_count": item.get("reshares_count", 0),
                    "poster_url": item["poster_url"],
                    "video_url": backend_media_url,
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

        # 6. Remove any legacy pre-seeded dummy Collections (`Jannah Reminders`, `Quran Reflections`,
        #    `Duas for Peace`, `Parenting & Character`) so `/saved` ONLY shows collections & bookmarks
        #    explicitly created/saved by the user.
        dummy_titles = [
            "Jannah Reminders",
            "Quran Reflections",
            "Duas for Peace",
            "Parenting & Character",
        ]
        removed_cols, _ = Collection.objects.filter(title__in=dummy_titles).delete()
        if removed_cols:
            self.stdout.write(
                self.style.WARNING(
                    f"Removed {removed_cols} legacy dummy Collection(s) so /saved starts clean."
                )
            )

        # Ensure today's Fajr DailyWatchSession exists for al.mashood017@gmail.com (without overwriting real watch progress)
        from apps.feed.api import compute_current_fajr_cycle

        cycle_date, _ = compute_current_fajr_cycle()
        DailyWatchSession.objects.get_or_create(
            user=mashood,
            fajr_cycle_date=cycle_date,
            defaults={
                "watched_clip_ids": [],
                "watched_count": 0,
                "extra_quota_granted": 0,
            },
        )

        self.stdout.write(
            self.style.SUCCESS(
                "Seeded verified catalog clips and clean Fajr session under al.mashood017@gmail.com (zero dummy Collections)."
            )
        )
