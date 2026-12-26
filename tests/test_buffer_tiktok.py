import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

from content_engine import buffer_tiktok
from content_engine.shorts_distribution import dispatch_review, check_tiktok_direct, manual_tiktok_key, _upload_key


class BufferTikTokTests(TestCase):
    def setUp(self):
        self.token = "fake-buffer-test-key"
        self.channel = {"username": "example", "channel": "channel-1", "org": "org-1"}
        self.channel_row = {"name": "@example", "service": "tiktok", "id": "channel-1",
                            "isDisconnected": False, "isLocked": False, "isQueuePaused": False,
                            "allowedActions": ["scheduleUpdates"]}
        self.responses = [{"data": {"account": {"organizations": [{"id": "org-1"}]}}},
                          {"data": {"channels": [self.channel_row]}}]
        self.store = Mock()
        self.store.read_upload.return_value = None
        self.store.claim_upload.return_value = None
        key = patch.dict("os.environ", {"TAK_AUTO_OAUTH_ENCRYPTION_KEY": Fernet.generate_key().decode()})
        key.start()
        self.addCleanup(key.stop)
        self.draft = {"targets": {"tiktok": "tt"}, "accounts": {"tiktok": {"id": "tt", "buffer": self.channel}},
                      "mode": "public_selected", "sha256": "x", "title": "제목", "caption": "소개",
                      "tiktok_direct": {"buffer": True, "privacy_level": "PUBLIC_TO_EVERYONE", "is_aigc": False}}

    def test_masked_key_never_reaches_buffer(self):
        with patch.object(buffer_tiktok, "_request") as request:
            with self.assertRaisesRegex(ValueError, "가려진 키"):
                buffer_tiktok.connect(Path("."), "•" * 32 + "test", "@example")
            request.assert_not_called()

    def test_http_error_identifies_cause_without_disclosing_token(self):
        from io import BytesIO
        from urllib.error import HTTPError
        for code, headers, message in (
            (401, {}, "API 키를 거부"),
            (403, {"WWW-Authenticate": "Bearer error=insufficient_scope"}, "권한이 부족"),
            (403, {"Content-Type": "text/html"}, "서버의 요청을 차단"),
        ):
            error = HTTPError("https://api.buffer.com", code, "", headers, BytesIO(self.token.encode()))
            with patch.object(buffer_tiktok, "build_opener") as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaisesRegex(buffer_tiktok.BufferError, message) as failure:
                    buffer_tiktok.BufferTikTok(self.token).channel("example")
                self.assertNotIn(self.token, str(failure.exception))

    def test_connection_verifies_channel_and_encrypts_key(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"TAK_AUTO_DATA_BACKEND": "file"}), \
                patch.object(buffer_tiktok, "_request", side_effect=self.responses) as request:
            path = Path(directory)
            self.assertEqual(buffer_tiktok.connect(path, self.token, "@example"), self.channel)
            self.assertEqual(request.call_count, 2)
            encrypted = (path / buffer_tiktok.TOKEN_FILE_NAME).read_bytes()
            self.assertNotIn(self.token.encode(), encrypted)
            client, channel = buffer_tiktok.connection(path)
        self.assertEqual((client.key, channel), (self.token, self.channel))

    def test_wrong_channel_never_replaces_connection(self):
        with patch.object(buffer_tiktok, "_request", side_effect=self.responses):
            with self.assertRaises(buffer_tiktok.BufferError):
                buffer_tiktok.connect(self.store, self.token, "@another")
        self.store.save_buffer_connection.assert_not_called()

    def test_manual_duplicate_is_blocked_before_upload(self):
        self.store.read_upload.return_value = {"video_id": "existing"}
        client = Mock()
        with patch.object(buffer_tiktok, "connection", return_value=(client, self.channel)):
            result = dispatch_review(self.draft, Path("clip.mp4"), self.store, data_dir=Path("."))
        self.store.read_upload.assert_called_once_with(manual_tiktok_key("x"))
        self.assertEqual(result["tiktok"]["state"], "manual")
        client.publish.assert_not_called()
        self.store.claim_upload.assert_not_called()

    def test_scheduled_post_checks_returned_time_and_never_falls_back_to_immediate(self):
        client = buffer_tiktok.BufferTikTok(self.token)
        when = "2099-01-15T00:07:00Z"
        post = {"id": "receipt", "channelId": "channel-1", "channelService": "tiktok",
                "schedulingType": "automatic", "status": "scheduled", "dueAt": "2099-01-15T00:07:00.000Z"}
        with patch.object(client, "channel", return_value=self.channel), \
                patch.object(client, "upload", return_value="asset"), \
                patch.object(client, "query", side_effect=[
                    {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "receipt"}}},
                    {"post": post}, {"post": {**post, "dueAt": "2099-01-15T00:08:00Z"}},
                ]) as query:
            result = client.publish(Path("clip.mp4"), self.channel, "소개", ai=False,
                                    on_initialized=Mock(), publish_at=when)
            self.assertEqual(result["state"], "scheduled")
            body = query.call_args_list[0].kwargs["input"]
            self.assertEqual((body["mode"], body["dueAt"]), ("customScheduled", when))
            self.assertEqual(client.status("receipt", self.channel, publish_at=when)["state"], "check_provider")

    def test_immediate_post_reserves_receipt_and_status_only_never_reposts(self):
        self.draft["tiktok_caption"] = "틱톡용 소개"
        post = {"id": "receipt", "channelId": "channel-1", "channelService": "tiktok",
                "schedulingType": "automatic", "status": "sending"}
        replies = self.responses + [
            {"id": "asset", "type": "video", "status": "ready"},
            {"data": {"createPost": {"__typename": "PostActionSuccess", "post": {"id": "receipt"}}}},
            {"data": {"post": post}}, {"data": {"post": {**post, "status": "sent"}}},
        ]
        client = buffer_tiktok.BufferTikTok(self.token)
        with TemporaryDirectory() as directory, patch.object(buffer_tiktok, "_request", side_effect=replies) as request, \
                patch.object(buffer_tiktok, "connection", return_value=(client, self.channel)):
            clip = Path(directory) / "clip.mp4"
            clip.write_bytes(b"test")
            result = dispatch_review(self.draft, clip, self.store, data_dir=clip.parent)
            self.assertEqual(result["tiktok"]["state"], "processing")
            self.store.complete_upload.assert_not_called()
            key = _upload_key(self.draft, "tiktok")
            self.store.record_tiktok_direct_request.assert_called_once_with(key, "receipt", buffer_post=True)
            self.store.read_upload.return_value = {"request_id": "receipt", "buffer_post": True}
            self.assertEqual(check_tiktok_direct(self.draft, self.store, data_dir=clip.parent)["state"], "posted")
            self.store.complete_upload.assert_called_once_with(key, "receipt")
            self.assertEqual(request.call_count, 6)
            body = json.loads(request.call_args_list[3].args[2])["variables"]["input"]
            self.assertEqual((body["mode"], body["schedulingType"]), ("shareNow", "automatic"))
            self.assertEqual(body["text"], "틱톡용 소개")
            self.assertEqual(body["assets"], [{"video": {"id": "asset"}}])
