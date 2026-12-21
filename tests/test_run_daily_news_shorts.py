import sqlite3
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from pathlib import Path

from scripts.run_daily_news_shorts import news_summary, upload_one


class DailyNewsSummaryTests(TestCase):
    def test_summary_skips_photo_caption_for_actual_news_detail(self):
        title = "지역 철도 공사 착수"
        caption = "▲ 관계자(가운데)가 사업 현장에서 발언하고 있다."
        fact = "두 역을 잇는 구간의 공사가 내년 상반기에 시작된다."
        self.assertEqual(news_summary(f"{caption} {fact}", title), fact)
        self.assertEqual(news_summary(caption, title), "")
        self.assertEqual(news_summary("철도 공사 관계자는 다음 달에 더 구체적인 내용을...", title), "")
        self.assertEqual(news_summary("지역 철도 공사 현장에서 작업자들이 선로를 살펴보는 모습.", title), "")
        self.assertEqual(news_summary("홍길동 기자" + fact, title), fact)


class DailyShortsUploadTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE uploads(key TEXT PRIMARY KEY, video_id TEXT)")
        self.client = Mock()
        self.client.upload_short.return_value = SimpleNamespace(video_id="example1234")
        self.client.get_video_status.return_value = SimpleNamespace(
            found=True, privacy_status="private", upload_status="processed",
        )

    def upload(self):
        return upload_one(self.db, "channel:2026-12-20:1", self.client, Path("part.mp4"), "title", "caption")

    def test_private_only_and_run_again_does_not_insert(self):
        self.assertFalse(self.upload()["reused"])
        self.assertTrue(self.upload()["reused"])
        self.client.upload_short.assert_called_once_with(
            video_path=Path("part.mp4"), title="title", description="caption", privacy_status="private",
        )

    def test_public_approval_reuses_the_private_video_without_a_second_upload(self):
        self.upload()
        self.client.get_video_status.return_value.privacy_status = "public"
        result = upload_one(self.db, "channel:2026-12-20:1", self.client, Path("part.mp4"), "title", "caption",
                            privacy_status="public", channel_id="owned-channel")
        self.assertEqual(result, {"video_id": "example1234", "visibility": "public", "reused": True})
        self.client.upload_short.assert_called_once()
        self.client.make_video_public.assert_called_once_with("example1234", "owned-channel")

    def test_uncertain_response_does_not_upload_twice(self):
        self.client.upload_short.side_effect = OSError
        with self.assertRaises(OSError):
            self.upload()
        with self.assertRaises(ValueError):
            self.upload()
        self.client.upload_short.assert_called_once()

    def test_status_failure_preserves_returned_id_for_recheck(self):
        self.client.get_video_status.side_effect = [OSError, self.client.get_video_status.return_value]
        with self.assertRaises(OSError):
            self.upload()
        self.assertTrue(self.upload()["reused"])
        self.client.upload_short.assert_called_once()

    def test_shared_upload_claim_is_reused_on_a_new_runner(self):
        shared_store = Mock()
        shared_store.claim_upload.side_effect = [None, {"status": "uploaded", "video_id": "example1234"}]
        key = "daily-news:channel:2026-12-20:1"
        for _ in range(2):
            with sqlite3.connect(":memory:") as runner_db:
                upload_one(runner_db, key, self.client, Path("part.mp4"), "title", "caption",
                           shared_store=shared_store)
        shared_store.complete_upload.assert_called_once_with(key, "example1234")
        self.client.upload_short.assert_called_once()
