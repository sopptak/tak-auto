import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from content_engine import longform_review as lf
from content_engine import longform_publish as pub

def record():
    return lf.register([], json.dumps({"episode":1,"date":"2026-12-26","title":"인생의 후반전",
      "script":"원고","duration_seconds":2150,"video_url":pub.PUBLIC_URL+"/longform-review/video/1/1",
      "thumbnail_url":"https://example.com/thumb","description":"설명","chapters":"00:00 시작"}))

class LongformPublicationTests(unittest.TestCase):
    def test_explicit_approval_queues_only_latest(self):
        rows = record()
        self.assertNotIn("publish_state", rows[0])
        with self.assertRaises(ValueError):
            pub.approve(rows,1,2,"")
        queued = pub.approve(rows,1,1,"확인")
        self.assertEqual(queued[0]["status"],"approved")
        self.assertEqual(queued[0]["publish_state"],"queued")
        self.assertEqual(queued[0]["publish_channel_id"],pub.CHANNEL_ID)
        with self.assertRaises(ValueError):
            pub.approve(queued,1,1,"")
        with self.assertRaises(ValueError):
            lf.review(queued,1,1,"revision","change")
        self.assertIn("검수 승인 및 공개 게시", lf.page(rows, "token", auto_mode=True))
        self.assertIn("자동 게시 대기", lf.page(queued, "token", auto_mode=True))

    def test_daily_review_single_approval_for_completed_revision(self):
        rows = record()
        item = rows[0]
        item.update(episode=4, duration_seconds=0, video_url="", thumbnail_url="")
        self.assertNotIn("한국어 완성본 승인 · 공개 게시", lf.page(rows, "token", auto_mode=True))
        with self.assertRaises(ValueError):
            pub.approve(rows, 4, 1, "")
        item.update(duration_seconds=2100, video_url=pub.PUBLIC_URL+"/longform-review/video/4/1",
                    thumbnail_url=pub.PUBLIC_URL+"/longform-review/thumbnail/4/1")
        page = lf.page(rows, "token", auto_mode=True)
        self.assertEqual(page.count("한국어 완성본 승인 · 공개 게시"), 1)
        self.assertIn("<video controls", page)
        queued = pub.approve(rows, 4, 1, "")
        self.assertEqual(queued[0]["publish_state"], "queued")
        self.assertNotIn("한국어 완성본 승인 · 공개 게시", lf.page(queued, "token", auto_mode=True))

    def test_short_edition_requires_explicit_approval(self):
        rows = record()
        rows[0].update(episode=5, duration_seconds=780, video_url=pub.PUBLIC_URL+"/longform-review/video/5/1")
        self.assertNotIn("publish_state", rows[0])
        self.assertEqual(pub.approve(rows, 5, 1, "")[0]["publish_state"], "queued")
        for seconds in (599, 901, 1799, 3601):
            self.assertFalse(lf.valid_duration(5, seconds))
        self.assertFalse(lf.valid_duration(4, 780))
        self.assertTrue(lf.valid_duration(6, 2100))

    def test_existing_approved_not_automatically_queued(self):
        approved = lf.review(record(),1,1,"approved","")
        self.assertNotIn("publish_state",approved[0])
        self.assertIn("공개 게시 시작",lf.page(approved,"token",auto_mode=True))
        self.assertEqual(pub.approve(approved,1,1,"")[0]["publish_state"],"queued")

    def test_wrong_channel_or_missing_thumbnail_no_upload(self):
        item = pub.approve(record(),1,1,"")[0]
        db = Mock()
        c = Mock()
        db.thumbnail.return_value = None
        pub._job(db,item,build_client=lambda:c)
        db.change.assert_called_once_with(1,1,{"queued","waiting_connection","waiting_thumbnail"},"waiting_thumbnail")
        c.upload_short.assert_not_called()
        db.reset_mock()
        item["publish_channel_id"]="OTHER"
        pub._job(db,item,build_client=lambda:c)
        db.change.assert_not_called()
        c.upload_short.assert_not_called()

    def test_receipt_prevents_duplicate_and_public_confirmation_required(self):
        item = pub.approve(record(),1,1,"")[0]
        db = Mock()
        db.thumbnail.return_value = b"jpeg"
        db.size.return_value = 12
        db.read_range.return_value = b"0000ftyp0000"
        db.change.return_value = True
        c = Mock()
        c.upload_short.return_value = SimpleNamespace(video_id="abcdefghijk")
        c.get_video_status.side_effect = [SimpleNamespace(found=True, upload_status="processed",processing_status="succeeded",privacy_status="private"),
                                          SimpleNamespace(found=True, upload_status="processed",processing_status="succeeded",privacy_status="public")]
        pub._job(db,item,build_client=lambda:c)
        self.assertEqual(c.upload_short.call_args.kwargs["privacy_status"], "private")
        c.set_thumbnail.assert_called_once()
        c.make_video_public.assert_called_with("abcdefghijk",pub.CHANNEL_ID)
        self.assertTrue(any(call.args[3]=="published" for call in db.change.call_args_list))
        item["publish_state"]="uploading"
        pub._job(db,item,build_client=lambda:c)
        c.upload_short.assert_called_once()

    def test_unknown_upload_never_retries(self):
        item = pub.approve(record(),1,1,"")[0]
        db = Mock()
        db.thumbnail.return_value = b"jpeg"
        db.size.return_value = 12
        db.read_range.return_value = b"0000ftyp0000"
        db.change.return_value = True
        c = Mock()
        c.upload_short.side_effect = pub.YouTubeAPIError("unknown")
        pub._job(db,item,build_client=lambda:c)
        self.assertTrue(any(call.args[3]=="upload_uncertain" for call in db.change.call_args_list))
        c.make_video_public.assert_not_called()
        item["publish_state"]="upload_uncertain"
        pub._job(db,item,build_client=lambda:c)
        c.upload_short.assert_called_once()

if __name__ == "__main__":
    unittest.main()
