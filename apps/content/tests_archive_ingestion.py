"""Unit tests for Internet Archive curated short Islamic clip ingestion."""
from unittest.mock import patch

from django.test import TestCase

from apps.content.archive_ingestion import (
    ArchiveCandidate,
    ScreeningResult,
    get_or_create_curated_creator,
    infer_topic_slug,
    ingest_single_candidate,
    parse_archive_duration,
    select_best_mp4_file,
)
from apps.content.models import Clip, UploadedMedia


class ArchiveIngestionUnitTests(TestCase):
    def setUp(self):
        self.creator = get_or_create_curated_creator("test_archive_creator")
        self.topics = {
            "quran": "Quran & Tafsir",
            "hadith": "Hadith & Sunnah",
            "seerah": "Seerah",
            "tazkiyah": "Tazkiyah (Soul)",
        }
        self.candidate = ArchiveCandidate(
            identifier="surah-ikhlas-reflection",
            filename="surah_ikhlas.mp4",
            download_url="https://archive.org/download/surah-ikhlas-reflection/surah_ikhlas.mp4",
            source_page_url="https://archive.org/details/surah-ikhlas-reflection",
            raw_title="Surah Al-Ikhlas Reflection",
            raw_description="A short reflection on sincerity and Surah Al-Ikhlas.",
            creator="Ustadh Example",
            duration_seconds=95,
            size_bytes=5 * 1024 * 1024,
            query_hint="quran",
        )

    def test_parse_archive_duration(self):
        self.assertEqual(parse_archive_duration("125.4"), 125)
        self.assertEqual(parse_archive_duration("02:05"), 125)
        self.assertEqual(parse_archive_duration("00:01:45"), 105)
        self.assertIsNone(parse_archive_duration("invalid"))
        self.assertIsNone(parse_archive_duration(None))

    def test_select_best_mp4_file_filters_duration_and_watermarks(self):
        files = [
            # Too long (> 180s)
            {"name": "full_lecture.mp4", "length": "900", "size": str(20 * 1024 * 1024), "source": "original"},
            # Watermark name
            {"name": "tiktok_clip.mp4", "length": "60", "size": str(3 * 1024 * 1024), "source": "original"},
            # Valid derivative
            {"name": "reminder_small.mp4", "length": "90", "size": str(2 * 1024 * 1024), "source": "derivative"},
            # Valid original (should win)
            {"name": "reminder_hd.mp4", "length": "90", "size": str(6 * 1024 * 1024), "source": "original"},
        ]
        chosen = select_best_mp4_file(files)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["name"], "reminder_hd.mp4")

    def test_infer_topic_slug(self):
        slugs = set(self.topics.keys())
        self.assertEqual(infer_topic_slug("Surah Al-Fatiha recitation", slugs), "quran")
        self.assertEqual(infer_topic_slug("Authentic Hadith from Bukhari", slugs), "hadith")
        self.assertEqual(infer_topic_slug("Life of Prophet Muhammad Seerah", slugs), "seerah")

    @patch("apps.content.archive_ingestion.verify_submission")
    @patch("apps.content.archive_ingestion.screen_and_enrich_candidate")
    @patch("apps.content.archive_ingestion.probe_video_bytes", return_value=(95, 720, 1280))
    @patch("apps.content.archive_ingestion.download_candidate_bytes", return_value=b"fake-mp4-" * 30000)
    def test_ingest_skips_watermarked_clips(
        self, _mock_dl, _mock_probe, mock_screen, mock_verify
    ):
        mock_screen.return_value = ScreeningResult(
            accepted=False,
            has_social_watermark=True,
            title="Test",
            description="Test",
            topic_slug="quran",
            speaker="Test",
            reason="TikTok logo visible",
        )
        status, detail = ingest_single_candidate(
            self.candidate, creator=self.creator, topics_by_slug=self.topics
        )
        self.assertEqual(status, "skipped_watermark")
        self.assertIn("watermark", detail)
        mock_verify.assert_not_called()
        self.assertEqual(Clip.objects.count(), 0)

    @patch("apps.content.archive_ingestion.save_to_quarantine", return_value="q/test.mp4")
    @patch("apps.content.archive_ingestion.verify_submission")
    @patch("apps.content.archive_ingestion.screen_and_enrich_candidate")
    @patch("apps.content.archive_ingestion.probe_video_bytes", return_value=(95, 720, 1280))
    @patch("apps.content.archive_ingestion.download_candidate_bytes", return_value=b"unique-mp4-" * 30000)
    def test_ingest_publishes_approved_clip_and_skips_duplicate(
        self, _mock_dl, _mock_probe, mock_screen, mock_verify, _mock_save
    ):
        mock_screen.return_value = ScreeningResult(
            accepted=True,
            has_social_watermark=False,
            title="Sincerity in Surah Al-Ikhlas",
            description="A calm reflection on purity of faith in Surah Al-Ikhlas.",
            topic_slug="quran",
            speaker="Ustadh Example",
        )

        def _approve(clip_id):
            Clip.objects.filter(id=clip_id).update(
                verification_status=Clip.VerificationStatus.APPROVED
            )

        mock_verify.side_effect = _approve

        status, _detail = ingest_single_candidate(
            self.candidate, creator=self.creator, topics_by_slug=self.topics
        )
        self.assertEqual(status, "approved")
        self.assertEqual(Clip.objects.count(), 1)
        clip = Clip.objects.first()
        self.assertEqual(clip.title, "Sincerity in Surah Al-Ikhlas")
        self.assertEqual(clip.filter_key, "quran")
        self.assertEqual(clip.aspect_ratio, "9:16")

        # Second run with same bytes should skip as duplicate
        status2, _detail2 = ingest_single_candidate(
            self.candidate, creator=self.creator, topics_by_slug=self.topics
        )
        self.assertEqual(status2, "skipped_duplicate")
        self.assertEqual(UploadedMedia.objects.count(), 1)
