from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from content_engine.daily_news_review import DailyNewsMediaAssets, KST, prepare_scheduled_news


class DailyNewsReviewTests(TestCase):
    now = datetime(2026, 12, 20, 9, 7, tzinfo=KST)
    media = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32

    def request(self, *, date="2026-12-20", count=5):
        return json.dumps({"date": date, "article_count": count}).encode() + b"\n" + self.media

    def test_scheduler_only_saves_one_private_review(self):
        store = Mock()
        store.save.return_value = {"date": "2026-12-20", "asset_id": "a" * 32, "article_count": 5, "reused": False}
        body = self.request()
        result = prepare_scheduled_news(BytesIO(body), len(body), store, now=self.now)
        self.assertEqual(result["status"], "review_ready")
        store.save.assert_called_once_with(self.now.date(), 5, self.media)
        self.assertEqual([call[0] for call in store.method_calls], ["save"])

    def test_wrong_date_or_story_count_or_incomplete_file_cannot_stage(self):
        store = Mock()
        for body, length in [(self.request(date="2026-12-19"), None), (self.request(count=4), None),
                             (self.request()[:-2], len(self.request()))]:
            with self.assertRaises(ValueError):
                prepare_scheduled_news(BytesIO(body), length or len(body), store, now=self.now)
        store.save.assert_not_called()

    def test_prepared_video_is_restored_after_local_storage_has_gone(self):
        from hashlib import sha256

        store = Mock()
        asset_id = "a" * 32
        manifest = {"asset_id": asset_id, "filename": "daily-news.mp4", "size_bytes": len(self.media),
                    "created_at": self.now.isoformat(), "sha256": sha256(self.media).hexdigest(), "sha256_source": "upload"}
        store.load_media.return_value = (manifest, self.media)
        with TemporaryDirectory() as first, TemporaryDirectory() as restarted:
            for directory in (first, restarted):
                media = DailyNewsMediaAssets(Path(directory), "", allow_private_without_key=True, daily_store=lambda: store)
                self.assertEqual(media.get_asset(asset_id).path.read_bytes(), self.media)
        self.assertEqual(store.load_media.call_count, 2)
