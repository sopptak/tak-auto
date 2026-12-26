import json
import unittest
import io
from email.message import Message
from unittest.mock import patch, Mock
from urllib.parse import urlencode

from content_engine import longform_review as lf


class LongformReviewTests(unittest.TestCase):
    def package(self, **kwargs):
        p = {"episode": 1, "date": "2026-12-26", "title": "인생의 후반전", "script": "<script>safe</script>",
             "duration_seconds": 2400, "video_url": "https://example.com/video", "thumbnail_url": "https://example.com/thumb"}
        p.update(kwargs)
        return json.dumps(p)

    def test_register_review_publish_manually(self):
        pending = lf.register([], self.package())
        self.assertEqual(pending[0]["status"], "pending")
        approved = lf.review(pending, 1, 1, "approved", "좋음")
        self.assertEqual(pending[0]["status"], "pending")
        published = lf.review(approved, 1, 1, "published", "", "https://www.youtube.com/watch?v=example")
        self.assertEqual(published[0]["status"], "published")
        with self.assertRaises(ValueError):
            lf.register(published, self.package(replace=True))

    def test_revision_and_stale_approval(self):
        pending = lf.register([], self.package())
        revised = lf.review(pending, 1, 1, "revision", "목소리 수정")
        with self.assertRaises(ValueError):
            lf.register(revised, self.package())
        newer = lf.register(revised, self.package(replace=True))
        self.assertEqual(newer[0]["revision"], 2)
        self.assertEqual(newer[0]["status"], "pending")
        with self.assertRaises(ValueError):
            lf.review(newer, 1, 1, "approved", "")

    def test_incomplete_cannot_approve_or_publish(self):
        pending = lf.register([], self.package(duration_seconds=0, video_url=""))
        for status in ("approved", "published", "revision"):
            with self.assertRaises(ValueError):
                lf.review(pending, 1, 1, status, "")

    def test_link_and_markup_safety(self):
        for bad in ("javascript:alert(1)", "https://name:password@example.com", "https://exa mple.com"):
            with self.assertRaises(ValueError):
                lf.register([], self.package(video_url=bad))
        html = lf.page(lf.register([], self.package()), "csrf")
        self.assertNotIn("<script>safe</script>", html)
        self.assertIn("&lt;script&gt;safe&lt;/script&gt;", html)
        self.assertIn("/longform-review/decision", html)

    def test_history_uses_korea_time_and_approved_is_not_published(self):
        self.assertEqual(lf._history_time("2026-12-25T22:52:25.888Z"), "2026-12-26 07:52")
        self.assertEqual(lf._history_time("2026-12-26T03:00:27.904814+00:00"), "2026-12-26 12:00")
        self.assertEqual(lf._history_time("invalid"), "시간 확인 불가")
        rows = lf.register([], self.package())
        rows = lf.review(rows, 1, 1, "approved", "test")
        rows[0]["history"][0]["at"] = "2026-12-25T22:52:25.888Z"
        html = lf.page(rows, "csrf")
        self.assertIn("검수 이력 (한국시간)", html)
        self.assertIn("2026-12-26 07:52", html)
        self.assertIn("검수 승인 · 미게시", html)
        self.assertNotIn('value="approved"', html)
        self.assertIn('value="published"', html)
        self.assertEqual(rows[0]["status"], "approved")

    def test_validation(self):
        for bad in ({"episode": True}, {"duration_seconds": 120}, {"date": "not a date"}, {"title": ""}):
            with self.assertRaises(ValueError):
                lf.register([], self.package(**bad))

    def test_authenticated_route_registers_and_redirects_without_publishing(self):
        from scripts import run_trend_content_mvp as web
        handler = object.__new__(web.create_handler())
        handler._require_auth = Mock(return_value=True)
        handler._respond = Mock()
        handler._redirect = Mock()
        payload = urlencode({"_tak_csrf": web._LOCAL_CSRF_TOKEN, "package": self.package()}).encode()
        handler.headers = Message()
        handler.headers["Content-Length"] = str(len(payload))
        handler.rfile = io.BytesIO(payload)
        with patch.object(web, "_read_json", return_value=[]), patch.object(web, "_write_json") as write:
            handler._handle_longform_review("/longform-review/register")
        self.assertEqual(write.call_args.args[1][0]["status"], "pending")
        handler._redirect.assert_called_once_with("/longform-review")
        handler._respond.assert_not_called()

    def test_invalid_csrf_never_writes(self):
        from scripts import run_trend_content_mvp as web
        handler = object.__new__(web.create_handler())
        handler._require_auth = Mock(return_value=True)
        handler._respond = Mock()
        payload = urlencode({"_tak_csrf": "wrong", "package": self.package()}).encode()
        handler.headers = Message()
        handler.headers["Content-Length"] = str(len(payload))
        handler.rfile = io.BytesIO(payload)
        with patch.object(web, "_write_json") as write:
            handler._handle_longform_review("/longform-review/register")
        write.assert_not_called()
        self.assertEqual(handler._respond.call_args.args[1], 403)


if __name__ == "__main__":
    unittest.main()
