import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from content_engine.media_assets import MediaAssetStore
from content_engine.threads_publisher import ThreadsClient
from content_engine.tiktok_publisher import TikTokClient, _upload_chunk
from content_engine.youtube_publisher import WAITING_PROCESSING, YouTubeAPIError, YouTubeVideoStatus
from scripts.review_and_send_short import apply_youtube_cover, destinations, print_review, send_approved


class ReviewedShortDistributionTests(TestCase):
    def test_web_dispatch_uses_the_server_resolved_media_directory(self):
        with TemporaryDirectory() as temporary:
            configured = Path(temporary) / "configured"
            effective = Path(temporary) / "fallback"
            key = "a" * 32
            origin = "https://media.example.com"
            payload = b"\x00\x00\x00\x18ftypmp42" + b"\0" * 32
            asset = MediaAssetStore(effective, key, origin).save_stream(io.BytesIO(payload), len(payload), "news.mp4")
            manifest = print_review(asset.path, {"threads": "account"}, "오늘의 뉴스", "", asset.asset_id)
            with patch.dict(os.environ, {"TAK_AUTO_DATA_DIR": str(configured),
                                         "TAK_AUTO_MEDIA_SIGNING_KEY": key, "TAK_AUTO_PUBLIC_URL": origin}):
                with patch("scripts.review_and_send_short._threads_client") as client:
                    client.return_value.get_profile.return_value.id = "account"
                    calls = destinations(manifest, asset.path, None, approved_web_review=True, data_dir=effective)
                    self.assertEqual(set(calls), {"threads"})
                    client.assert_called_once_with(data_dir=effective)
                    client.return_value.publish_video.assert_not_called()

    def test_approved_dispatch_sends_the_reviewed_caption_for_each_platform(self):
        with TemporaryDirectory() as temporary:
            data_dir = Path(temporary)
            key, origin = "a" * 32, "https://media.example.com"
            payload = b"\x00\x00\x00\x18ftypmp42" + b"\0" * 32
            asset = MediaAssetStore(data_dir, key, origin).save_stream(io.BytesIO(payload), len(payload), "short.mp4")
            caption = "가" * 650
            short_caption = "가" * 499 + "…"
            manifest = print_review(asset.path, {"threads": "th", "instagram": "ig"}, "제목", caption,
                                    asset.asset_id, threads_caption=short_caption)
            with patch.dict(os.environ, {"TAK_AUTO_MEDIA_SIGNING_KEY": key, "TAK_AUTO_PUBLIC_URL": origin}), \
                    patch("scripts.review_and_send_short._threads_client") as threads, \
                    patch("scripts.review_and_send_short.linked"), \
                    patch("scripts.review_and_send_short._publish_instagram_reel") as instagram:
                threads.return_value.get_profile.return_value.id = "th"
                calls = destinations(manifest, asset.path, None, approved_web_review=True, data_dir=data_dir)
                calls["threads"]()
                calls["instagram"]()
                self.assertEqual(threads.return_value.publish_video.call_args.kwargs["caption"], short_caption)
                self.assertEqual(instagram.call_args.args[0]["caption"], caption)

    def test_youtube_cover_waits_for_processing_success_and_never_runs_when_pending(self):
        client = Mock()
        for processing, expected in ((WAITING_PROCESSING, "processing"), ("failed", "needs_check"),
                                     ("succeeded", "applied")):
            client.reset_mock()
            client.wait_for_processing.return_value = YouTubeVideoStatus("clip-id", True, processing_status=processing)
            self.assertEqual(apply_youtube_cover(client, "clip-id", b"cover"), expected)
            client.wait_for_processing.assert_called_once_with("clip-id", attempts=6, interval_seconds=5)
            if expected == "applied":
                client.set_thumbnail.assert_called_once_with("clip-id", b"cover")
                self.assertEqual([call[0] for call in client.method_calls], ["wait_for_processing", "set_thumbnail"])
            else:
                client.set_thumbnail.assert_not_called()
        client.set_thumbnail.side_effect = YouTubeAPIError("rejected")
        self.assertEqual(apply_youtube_cover(client, "clip-id", b"cover"), "needs_check")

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
        initialized = Mock()

        def upload(*args, **kwargs):
            initialized.assert_called_once_with("draft-1", "https://upload.example")
            return 201
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "short.mp4"
            path.write_bytes(b"sample")
            transfer = Mock(side_effect=upload)
            client = TikTokClient("token", "account", json_transport=transport, upload_transport=transfer)
            self.assertEqual(client.send_video_draft(path, on_initialized=initialized), "draft-1")
        first = transport.call_args_list[0]
        self.assertTrue(first.args[1].endswith("/inbox/video/init/"))
        self.assertNotIn("post_info", first.kwargs["body"])
        transfer.assert_called_once()

    def test_real_chunk_transport_uses_the_signed_url_and_correct_put_headers(self):
        url = "https://open-upload-sg.tiktokapis.com/video/?upload_id=test&upload_token=signed-test"
        with patch("content_engine.tiktok_publisher.build_opener") as build:
            opener = build.return_value
            opener.open.return_value.__enter__.return_value.status = 201
            self.assertEqual(_upload_chunk(url, b"abc", start=4, total=7), 201)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_method(), "PUT")
        self.assertEqual(request.get_header("Content-range"), "bytes 4-6/7")
        self.assertEqual(request.get_header("Content-length"), "3")
        self.assertEqual(request.data, b"abc")

    def test_resume_uses_only_the_existing_tiktok_id_and_does_not_initialize_again(self):
        transport = Mock(side_effect=[
            {"data": {"status": "PROCESSING_UPLOAD", "uploaded_bytes": 0}},
            {"data": {"status": "SEND_TO_USER_INBOX"}},
        ])
        transfer = Mock(return_value=201)
        url = "https://open-upload.tiktokapis.com/video/?upload_id=test"
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "short.mp4"
            path.write_bytes(b"sample")
            client = TikTokClient("token", "account", json_transport=transport, upload_transport=transfer)
            self.assertEqual(client.resume_video_draft(path, "draft-1", url), "draft-1")
        transfer.assert_called_once_with(url, b"sample", start=0, total=6, timeout_seconds=60.0)
        self.assertEqual(transport.call_count, 2)
        for call in transport.call_args_list:
            self.assertTrue(call.args[1].endswith("/status/fetch/"))
            self.assertEqual(call.kwargs["body"], {"publish_id": "draft-1"})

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
