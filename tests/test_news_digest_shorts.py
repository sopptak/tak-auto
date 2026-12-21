import unittest
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from PIL import ImageColor
from content_engine.narrated_news import ACTIVE_HEADLINE, HEADLINE_STEP, HEADLINE_TOP, render_news_card
from content_engine.news_digest_shorts import NewsDigestPlanError, build_news_digest_storyboard, video_to_shorts_script
from scripts import render_daily_news_digest as cli


class NewsDigestShortsTests(unittest.TestCase):
    def setUp(self):
        self.today = date(2026, 12, 8)

    def brief(self, count):
        return {"date": self.today.isoformat(), "entries": [
            {"title": f"확인한 기사 제목 {index}", "summary": f"원문에서 확인한 핵심 사실 {index}입니다. 추가 확인이 필요합니다.",
             "source_url": f"https://publisher.example/news/{index}", "published": self.today.isoformat()}
            for index in range(count)
        ]}

    def test_five_stories_make_one_source_linked_storyboard(self):
        plan = build_news_digest_storyboard(self.brief(5), today=self.today)
        self.assertEqual(plan["status"], "review_required_before_video")
        self.assertEqual(plan["video_count"], 1)
        self.assertEqual([len(video["stories"]) for video in plan["videos"]], [5])
        self.assertEqual(plan["videos"][0]["stories"][0]["source_url"], "https://publisher.example/news/0")

    def test_ten_stories_make_two_complete_parts(self):
        plan = build_news_digest_storyboard(self.brief(10), today=self.today)
        self.assertEqual([len(video["stories"]) for video in plan["videos"]], [5, 5])
        self.assertEqual([story["number"] for video in plan["videos"] for story in video["stories"]], list(range(1, 11)))

    def test_six_headlines_share_one_video_and_highlight_only_the_active_story(self):
        plan = build_news_digest_storyboard(self.brief(6), today=self.today)
        self.assertEqual(plan["video_count"], 1)
        stories = plan["videos"][0]["stories"]
        self.assertEqual(len(stories), 6)
        frames = [render_news_card(stories, day=self.today.isoformat(), index=index) for index in (0, 5)]
        active = ImageColor.getrgb(ACTIVE_HEADLINE)
        row_color = lambda frame, index: frame.getpixel((606, HEADLINE_TOP + index * HEADLINE_STEP + 12))
        self.assertEqual(row_color(frames[0], 0), active)
        self.assertEqual(row_color(frames[1], 5), active)
        self.assertNotEqual(row_color(frames[1], 0), active)
        self.assertNotEqual(row_color(frames[0], 5), active)
        self.assertEqual(frames[0].crop((40, 265, 624, 341)).tobytes(),
                         frames[1].crop((40, 265, 624, 341)).tobytes())
        self.assertNotEqual(frames[0].crop((62, 794, 585, 1051)).tobytes(),
                            frames[1].crop((62, 794, 585, 1051)).tobytes())

    def test_short_storyboard_converts_to_branded_card_video_input(self):
        plan = build_news_digest_storyboard(self.brief(5), today=self.today)
        script = video_to_shorts_script(plan["videos"][0])
        self.assertEqual(script.brand, "탁자동")
        self.assertEqual(len(script.cards), 5)
        self.assertIn("원문에서 확인한 핵심 사실 0", script.cards[0])
        long = self.brief(5)
        long["entries"][0]["summary"] = "너무 긴 요약 " * 20
        long_plan = build_news_digest_storyboard(long, today=self.today)
        self.assertEqual(long_plan["needs_shortening_count"], 1)
        with self.assertRaises(NewsDigestPlanError):
            video_to_shorts_script(long_plan["videos"][0])

    def test_stale_or_unverified_brief_is_rejected(self):
        with self.assertRaises(NewsDigestPlanError):
            build_news_digest_storyboard({**self.brief(5), "date": "2026-12-07"}, today=self.today)
        with self.assertRaises(NewsDigestPlanError):
            build_news_digest_storyboard(self.brief(4), today=self.today)
        relay = self.brief(5)
        relay["entries"][0]["source_url"] = "https://news.google.com/rss/articles/1"
        with self.assertRaises(NewsDigestPlanError):
            build_news_digest_storyboard(relay, today=self.today)
        old = self.brief(5)
        old["entries"][0]["published"] = (self.today - timedelta(days=8)).isoformat()
        with self.assertRaises(NewsDigestPlanError):
            build_news_digest_storyboard(old, today=self.today)

    def test_local_renderer_stages_two_parts_and_preserves_existing_files(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        current = datetime.now(ZoneInfo("Asia/Seoul")).date()
        self.today = current
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "final.json"
            source.write_text(json.dumps(self.brief(10), ensure_ascii=False), encoding="utf-8")
            output_dir = root / "renders"
            def fake_render(_video, target, _ffmpeg, *, narrated):
                self.assertFalse(narrated)
                target.write_bytes(b"fake-video")
            with patch.object(cli, "render_news_video", side_effect=fake_render) as renderer:
                outputs = cli.render_brief(source, output_dir)
                self.assertEqual(renderer.call_count, 2)
            self.assertEqual(len(outputs), 2)
            self.assertEqual(outputs[0].read_bytes(), b"fake-video")
            self.assertIn("https://publisher.example/news/9", outputs[1].with_suffix(".txt").read_text(encoding="utf-8"))
            with self.assertRaises(NewsDigestPlanError):
                cli.render_brief(source, output_dir)
            self.assertEqual(outputs[0].read_bytes(), b"fake-video")


if __name__ == "__main__":
    unittest.main()
