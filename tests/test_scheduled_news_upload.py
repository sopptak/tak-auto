from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from content_engine import scheduled_news_upload as service


class ScheduledNewsTests(TestCase):
    def test_just_after_korean_midnight_rejects_yesterdays_digest(self):
        data = b'{"date":"2026-12-20","description":"source"}\n'
        with self.assertRaisesRegex(ValueError, "current date in Korea"):
            service.upload_scheduled_news(
                BytesIO(data), len(data), None, "", "",
                now=datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc),
            )

    def test_existing_day_is_blocked_before_youtube_is_called(self):
        data = b'{"date":"2026-12-20","description":"source"}\n'
        with self.assertRaisesRegex(ValueError, "first scheduled"):
            service.upload_scheduled_news(
                BytesIO(data), len(data), None, "", "",
                now=datetime(2026, 12, 20, 0, 7, tzinfo=timezone.utc),
            )

    def test_only_main_schedule_or_dispatch_can_upload(self):
        claims = {"repository": "sopptak/tak-auto", "ref": "refs/heads/main",
                  "workflow_ref": service.WORKFLOW, "event_name": "schedule"}
        with patch.object(service.KEYS, "get_signing_key_from_jwt", return_value=SimpleNamespace(key="key")):
            with patch.object(service.jwt, "decode", return_value=claims):
                self.assertTrue(service.authorize_workflow("Bearer token"))
                for event in ("pull_request", "push"):
                    claims["event_name"] = event
                    self.assertFalse(service.authorize_workflow("Bearer token"))
                claims.update(event_name="workflow_dispatch", ref="refs/heads/other")
                self.assertFalse(service.authorize_workflow("Bearer token"))
