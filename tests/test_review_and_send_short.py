from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from content_engine.threads_publisher import ThreadsClient
from content_engine.tiktok_publisher import TikTokClient
from scripts.review_and_send_short import send_approved


class ReviewedShortDistributionTests(TestCase):
    def test_threads_waits_for_processing_before_publish(self):
        transport = Mock(side_effect=[{"id": "123"}, {"status": "IN_PROGRESS"},
                                      {"status": "FINISHED"}, {"id": "456"}])
        post = ThreadsClient("token", transport=transport).publish_video(
            video_url="https://media.example/short.mp4", caption="news", sleep=Mock(),
        )
        self.assertEqual(post.id, "456")
        self.assertEqual([call.args[0] for call in transport.call_args_list],
                         ["POST", "GET", "GET", "POST"])
        self.assertTrue(transport.call_args.args[1].endswith("/threads_publish"))

    def test_tiktok_sends_only_to_inbox(self):
        transport = Mock(side_effect=[{"data": {"publish_id": "draft-1", "upload_url": "https://upload.example"}},
                                      {"data": {"status": "SEND_TO_USER_INBOX"}}])
        upload = Mock(return_value=201)
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "short.mp4"
            path.write_bytes(b"sample")
            client = TikTokClient("token", "account", json_transport=transport, upload_transport=upload)
            self.assertEqual(client.send_video_draft(path), "draft-1")
        first = transport.call_args_list[0]
        self.assertTrue(first.args[1].endswith("/inbox/video/init/"))
        self.assertNotIn("post_info", first.kwargs["body"])
        upload.assert_called_once()

    def test_modified_review_cannot_call_destination(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "review.json"
            path.write_text("{}", encoding="utf-8")
            with patch("scripts.review_and_send_short.destinations") as network:
                with self.assertRaises(ValueError):
                    send_approved(path, "wrong-code", Path(temporary) / "history.db")
                network.assert_not_called()

    def test_approved_batch_reuses_receipt_and_rejects_changed_video(self):
        import json
        from hashlib import sha256

        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            video = folder / "short.mp4"
            video.write_bytes(b"reviewed video")
            review = folder / "review.json"
            raw = json.dumps({"video": str(video), "sha256": sha256(video.read_bytes()).hexdigest(),
                              "targets": {"tiktok": "account"}}).encode()
            review.write_bytes(raw)
            approval = sha256(raw).hexdigest()
            ledger = folder / "history.db"
            send = Mock(return_value="inbox-draft-id")
            with patch("scripts.review_and_send_short.destinations", return_value={"tiktok": send}):
                self.assertEqual(send_approved(review, approval, ledger)["tiktok"]["state"], "inbox_draft")
                self.assertEqual(send_approved(review, approval, ledger)["tiktok"]["state"], "already_sent")
                video.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    send_approved(review, approval, ledger)
            send.assert_called_once()
