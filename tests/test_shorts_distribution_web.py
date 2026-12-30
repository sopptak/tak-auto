import io
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from content_engine.shorts_distribution import (
    _upload_key, dispatch_review, lookup_latest_tiktok_request, lookup_tiktok_draft, open_review, prepare_review, review_targets,
)
from scripts import run_trend_content_mvp as web


class DistributionWebTests(TestCase):
    def setUp(self):
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        path = Path(self.scratch.name) / "registered.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\0" * 32)
        self.asset = SimpleNamespace(path=path, filename="오늘의 뉴스.mp4", asset_id="test-asset")
        self.targets = review_targets({
            "youtube_shorts": {"account_id": "yt", "account_name": "Channel", "connected_at": "first",
                               "granted_scopes": "https://www.googleapis.com/auth/youtube.upload"},
            "tiktok": {"account_id": "tt", "granted_scopes": "video.upload"},
            "threads": {"account_id": "th", "granted_scopes": "threads_content_publish"},
            "instagram_reels": {"account_id": "ig", "granted_scopes":
                                "instagram_business_basic instagram_business_content_publish"},
        })
        self.store = patch.object(web, "_media_asset_store", return_value=Mock(get_asset=Mock(return_value=self.asset), list_assets=Mock(return_value=[])))
        self.store.start()
        self.addCleanup(self.store.stop)

    def handler(self, **fields):
        handler_class = web.create_handler()
        h = handler_class.__new__(handler_class)
        h.headers = Message()
        h.headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode({"_tak_csrf": web._LOCAL_CSRF_TOKEN, **fields}, doseq=True).encode()
        h.headers["Content-Length"] = str(len(body))
        h.rfile = io.BytesIO(body)
        h._validate_post_security = Mock(return_value=True)
        h._shorts_distribution_configs = Mock(return_value=self.targets)
        h._shorts_distribution_response = Mock()
        h._shorts_distribution_selection = Mock()
        return h

    def test_review_of_three_accounts_has_no_send(self):
        handler = self.handler(asset="test-asset", title="오늘의 1분뉴스", target=["youtube", "threads", "instagram"])
        with patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=False)
        send.assert_not_called()
        html = handler._shorts_distribution_response.call_args.args[0]
        for entry in ("YouTube", "Threads", "Instagram", "비공개", 'name="confirm"'):
            self.assertIn(entry, html)

    def test_opening_title_binds_reviewed_copy_but_retains_original_post_identity(self):
        from html import unescape
        import re
        from content_engine.media_assets import MediaAssetStore
        from scripts.review_and_send_short import digest

        store = MediaAssetStore(self.asset.path.parent, "", allow_private_without_key=True)
        original = self.asset.path.read_bytes()
        asset = store.save_stream(io.BytesIO(original), len(original), "clip.mp4")
        handler = self.handler(asset=asset.asset_id, title="경매에서 놓치기 쉬운 것", opening_title="경매의 함정",
                               mode="public_selected", target=["youtube"])

        def render(source, title, output):
            self.assertEqual(title, "경매의 함정")
            output.write_bytes(source.read_bytes() + b"rendered")

        with patch.object(web, "_media_asset_store", return_value=store), \
                patch("content_engine.shorts_opening._render", side_effect=render) as encode, \
                patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=False)
            html = handler._shorts_distribution_response.call_args.args[0]
            ticket = unescape(re.search(r'name="ticket" value="([^"]+)"', html)[1])
            draft = open_review(ticket, web._LOCAL_CSRF_TOKEN.encode(), self.targets)
            self.assertIn("첫 화면 제목 · 경매의 함정", html)
            self.assertIn("/shorts-distribution/media/" + draft["asset_id"], html)
            self.assertEqual(web._list_media_assets(), [asset])
            self.assertEqual(asset.path.read_bytes(), original)
            self.assertEqual(draft["sha256"], digest(store.get_asset(draft["asset_id"]).path))
            self.assertEqual(_upload_key(draft, "youtube"),
                             _upload_key({"sha256": digest(asset.path), "targets": draft["targets"]}, "youtube"))
            handler._handle_shorts_distribution(approve=False)
            encode.assert_called_once()
            send.assert_not_called()
            approved = self.handler(ticket=ticket, confirm="yes")
            send.side_effect = lambda d, clip, *args, **kwargs: self.assertEqual(
                clip.read_bytes(), original + b"rendered") or {}
            with patch.object(web, "_youtube_channel_vault"):
                approved._handle_shorts_distribution(approve=True)
            send.assert_called_once()

    def test_thumbnail_is_previewed_and_bound_to_the_review(self):
        from html import unescape
        import re

        cover_id = "c" * 64
        handler = self.handler(asset="test-asset", title="제목", target=["youtube", "instagram"],
                               cover_id=cover_id)
        with patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=False)
        send.assert_not_called()
        html = handler._shorts_distribution_response.call_args.args[0]
        self.assertIn(f"/shorts-distribution/cover/test-asset/{cover_id}.jpg", html)
        ticket = unescape(re.search(r'name="ticket" value="([^"]+)"', html)[1])
        draft = open_review(ticket, web._LOCAL_CSRF_TOKEN.encode(), self.targets)
        self.assertEqual(draft["cover_id"], cover_id)
        self.assertEqual(draft["asset_id"], self.asset.asset_id)

    def test_youtube_cover_failure_keeps_successful_video_receipt(self):
        draft, _ = prepare_review(self.asset, ["youtube"], self.targets, "제목", "", b"x" * 32,
                                  cover_id="c" * 64)
        store = Mock()
        store.claim_upload.return_value = None
        with patch("content_engine.shorts_distribution.destinations",
                   return_value={"youtube": lambda: ("video123", "needs_check")}):
            row = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)["youtube"]
        self.assertEqual(row["state"], "sent")
        self.assertEqual(row["cover"], "needs_check")
        store.complete_upload.assert_called_once_with(_upload_key(draft, "youtube"), "video123")

    def test_instagram_handoff_and_channel_only_status_and_retry(self):
        from content_engine.shorts_distribution_page import receipt
        draft, ticket = prepare_review(self.asset, ["youtube", "instagram"], self.targets, "제목", "",
                                       web._LOCAL_CSRF_TOKEN.encode(), mode="public_selected")
        store = Mock()
        store.claim_upload.return_value = None
        key = _upload_key(draft, "instagram")

        def submit(*, container_id, on_container):
            on_container(container_id or "123")

        calls = {"instagram": submit, "youtube": Mock(return_value="yt-id")}
        with patch("content_engine.shorts_distribution.destinations", return_value=calls):
            rows = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        store.record_instagram_container.assert_called_once_with(key, "123", "ig")
        store.complete_upload.assert_called_once_with(_upload_key(draft, "youtube"), "yt-id")
        self.assertIn("check_instagram", receipt(rows, ticket=ticket))
        status = self.handler(ticket=ticket, mode="check_instagram")
        retry = self.handler(ticket=ticket, mode="retry_instagram", confirm="yes")
        store.read_upload.return_value = {"instagram_account": "ig", "instagram_container": "123",
                                          "instagram_code": "timeout", "instagram_retryable": True}
        with patch.object(web, "_youtube_channel_vault", return_value=Mock(store=store)), \
                patch("content_engine.shorts_distribution.dispatch_review") as send:
            status._handle_shorts_distribution(approve=True)
            send.assert_not_called()
            store.read_upload.assert_called_once_with(key)
            self.assertIn("retry_instagram", status._shorts_distribution_response.call_args.args[0])
            send.return_value = {"instagram": rows["instagram"]}
            retry._handle_shorts_distribution(approve=True)
            self.assertEqual(send.call_args.args[0]["targets"], {"instagram": "ig"})
            self.assertTrue(send.call_args.kwargs["instagram_retry"])

    def test_instagram_retry_is_single_account_and_cannot_repeat(self):
        from content_engine.shorts_distribution_page import receipt
        draft, ticket = prepare_review(self.asset, ["instagram"], self.targets, "제목", "설명", b"x" * 32,
                                       mode="public_selected")
        store = Mock()
        store.claim_upload.return_value = {"status": "uploading"}
        store.claim_instagram_retry.side_effect = [{"instagram_container": "12345"}, None]
        send = Mock(return_value="reel-1")
        with patch("content_engine.shorts_distribution.destinations", return_value={"instagram": send}):
            results = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
            self.assertIn("Instagram만 다시 게시", receipt(results, ticket=ticket))
            send.assert_not_called()
            results = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent, instagram_retry=True)
            self.assertEqual(results["instagram"]["id"], "reel-1")
            with self.assertRaises(ValueError):
                dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent, instagram_retry=True)
            draft["targets"]["youtube"] = "yt"
            with self.assertRaises(ValueError):
                dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent, instagram_retry=True)
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["container_id"], "12345")
        store.complete_upload.assert_called_once_with(_upload_key(draft, "instagram"), "reel-1")

    def test_instagram_ambiguous_publish_remains_locked_and_reports_safe_error(self):
        from content_engine.instagram_publisher import InstagramAPIError
        from content_engine.trend_publishers import InstagramPublishUncertainError
        from content_engine.shorts_distribution_page import receipt
        draft, ticket = prepare_review(self.asset, ["instagram"], self.targets, "제목", "", b"x" * 32,
                                       mode="public_selected")
        store = Mock()
        store.claim_upload.return_value = None
        error = InstagramPublishUncertainError(InstagramAPIError("sensitive", stage="최종 게시", code="190/463"))
        with patch("content_engine.shorts_distribution.destinations", return_value={"instagram": Mock(side_effect=error)}):
            results = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        self.assertFalse(results["instagram"]["retryable"])
        html = receipt(results, ticket=ticket)
        self.assertIn("최종 게시", html)
        self.assertIn("190/463", html)
        self.assertNotIn("sensitive", html)
        self.assertNotIn("Instagram만 다시 게시", html)
        store.record_instagram_error.assert_called_once_with(_upload_key(draft, "instagram"), "최종 게시", "190/463", False)

    def test_pending_youtube_thumbnail_retry_uses_existing_upload_and_never_dispatches(self):
        from content_engine.youtube_publisher import YouTubeVideoStatus

        cover_id = "c" * 64
        _, ticket = prepare_review(self.asset, ["youtube", "instagram"], self.targets, "제목", "",
                                   web._LOCAL_CSRF_TOKEN.encode(), cover_id=cover_id, mode="public_selected")
        request = self.handler(ticket=ticket, mode="retry_youtube_cover")
        media = web._media_asset_store()
        media.cover_bytes.return_value = b"reviewed thumbnail"
        with patch.object(web, "_youtube_channel_vault") as vault, \
                patch("content_engine.shorts_distribution.upload_client") as factory, \
                patch("content_engine.shorts_distribution.dispatch_review") as send:
            provider = Mock()
            factory.return_value = (provider, None)
            provider.get_channel_profile.return_value.channel_id = "yt"
            provider.wait_for_processing.return_value = YouTubeVideoStatus("video-id", True, processing_status="succeeded")
            vault.return_value.store.read_upload.return_value = None
            request._handle_shorts_distribution(approve=True)
            factory.assert_not_called()
            self.assertEqual(request._shorts_distribution_selection.call_args.args[1], 400)
            vault.return_value.store.read_upload.return_value = {"video_id": "video-id"}
            request._handle_shorts_distribution(approve=True)
            send.assert_not_called()
            provider.upload_short.assert_not_called()
            provider.make_video_public.assert_not_called()
            provider.set_thumbnail.assert_called_once_with("video-id", b"reviewed thumbnail")
        html = request._shorts_distribution_response.call_args.args[0]
        self.assertIn("썸네일 전송 완료", html)
        self.assertIn("studio.youtube.com/video/video-id/edit", html)
        media.cover_bytes.assert_called_once_with(self.asset.asset_id, cover_id)

    def test_daily_review_requires_same_day_asset_and_only_public_destinations(self):
        daily = {"asset_id": self.asset.asset_id, "date": "2026-12-20", "title": "오늘의 1분뉴스 | 2026-12-20",
                 "article_count": 5, "caption": "12월 20일 주요 뉴스 5건"}
        with patch.object(web, "_today_news_review", return_value=daily), \
                patch("content_engine.shorts_distribution.dispatch_review") as send:
            request = self.handler(asset="test-asset", mode="daily_public")
            request._handle_shorts_distribution(approve=False)
            html = request._shorts_distribution_response.call_args.args[0]
            self.assertIn("일괄 공개 게시 승인", html)
            for platform in ("YouTube", "Threads", "Instagram"):
                self.assertIn(platform, html)
            self.assertNotIn("TikTok", html)
            request = self.handler(asset="other", mode="daily_public")
            request._handle_shorts_distribution(approve=False)
            self.assertEqual(request._shorts_distribution_selection.call_args.args[1], 400)
            send.assert_not_called()

    def test_public_review_selects_only_the_three_public_destinations(self):
        handler = self.handler(asset="test-asset", title="오늘의 1분뉴스", mode="public")
        with patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=False)
        send.assert_not_called()
        html = handler._shorts_distribution_response.call_args.args[0]
        self.assertIn("일괄 공개 게시 승인", html)
        self.assertIn("기존 영상 공개 전환", html)
        self.assertNotIn("<b>TikTok</b>", html)

    def test_public_review_rejects_retired_target(self):
        handler = self.handler(asset="test-asset", title="오늘의 1분뉴스", mode="public", target=["tiktok"])
        handler._handle_shorts_distribution(approve=False)
        self.assertEqual(handler._shorts_distribution_selection.call_args.args[1], 400)
        handler._shorts_distribution_response.assert_not_called()

    def test_public_picker_reviews_only_the_selected_channels(self):
        handler = self.handler(asset="test-asset", title="제목", mode="public_selected", target=["youtube", "threads"])
        handler._handle_shorts_distribution(approve=False)
        html = handler._shorts_distribution_response.call_args.args[0]
        self.assertIn("일괄 공개 게시 승인", html)
        self.assertIn("기존 영상 공개 전환", html)
        self.assertIn("<b>Threads</b>", html)
        self.assertNotIn("<b>Instagram</b>", html)

    def test_long_intro_has_a_separate_signed_threads_preview(self):
        from html import unescape
        import re

        caption = "토지 경매 검토 내용입니다. " * 45 + "#토지경매"
        handler = self.handler(asset="test-asset", title="제목", mode="public_selected",
                               caption=caption, target=["youtube", "threads", "instagram"])
        with patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=False)
        send.assert_not_called()
        html = handler._shorts_distribution_response.call_args.args[0]
        self.assertIn("YouTube·Instagram 소개글", html)
        self.assertIn("Threads 소개글", html)
        self.assertIn("#토지경매", html)
        self.assertIn("일괄 공개 게시 승인", html)
        ticket = unescape(re.search(r'name="ticket" value="([^"]+)"', html)[1])
        draft = open_review(ticket, web._LOCAL_CSRF_TOKEN.encode(), self.targets)
        self.assertEqual(draft["caption"], caption)
        self.assertLessEqual(len(draft["threads_caption"]), 500)
        self.assertTrue(draft["threads_caption"].endswith("…"))
        self.assertTrue(caption.startswith(draft["threads_caption"][:-1]))
        for selected, size in ((["threads"], 500), (["instagram"], 501)):
            draft, _ = prepare_review(self.asset, selected, self.targets, "제목", "가" * size, b"x" * 32,
                                      mode="public_selected")
            self.assertNotIn("threads_caption", draft)

    def test_buffer_review_keeps_original_and_shows_five_tiktok_tags(self):
        from content_engine.shorts_distribution_page import confirmation
        self.targets["tiktok"]["buffer"] = {"username": "tester"}
        direct = {"buffer": True, "username": "tester", "nickname": "테스트", "features": [],
                  "privacy": ["PUBLIC_TO_EVERYONE"]}
        caption = "토지 경매 대출 준비 순서\n#토지경매 #경락잔금대출 #경매대출 #경매자금계획 #부동산경매"
        original = caption + " #경매공부 #경매초보 #대출이자 #탁지점장 #경매노트"
        draft, ticket = prepare_review(self.asset, ["youtube", "threads", "instagram", "tiktok"],
                                       self.targets, "제목", original, b"x" * 32,
                                       mode="public_selected", direct=direct)
        saved = open_review(ticket, b"x" * 32, self.targets)
        self.assertEqual(saved["caption"], original)
        self.assertEqual(saved["tiktok_caption"], caption)
        html = confirmation(draft, ticket, "csrf")
        self.assertIn("YouTube·Threads·Instagram 소개글", html)
        self.assertIn("TikTok 소개글", html)
        self.assertEqual(html.count("#경매노트"), 1)

    def test_buffer_caption_respects_utf16_and_preserves_inline_text(self):
        from content_engine.shorts_distribution import _buffer_caption
        self.assertEqual(_buffer_caption("#가 #나 #다 #라 #마 #바 이후 내용"), "#가 #나 #다 #라 #마 이후 내용")
        self.assertEqual(_buffer_caption("가" * 2198 + "🙂"), "가" * 2198 + "🙂")
        self.assertEqual(_buffer_caption("가" * 2198 + "🙂🙂"), "가" * 2198 + "…")

    def test_receipts_are_read_only_and_show_partial_results(self):
        store = Mock()
        store.read_upload.side_effect = [{"video_id": "posted-id"}, None, {"instagram_stage": "영상 처리",
                                        "instagram_code": "timeout", "instagram_retryable": True}, None, None]
        self.targets.pop("tiktok")
        handler = self.handler(asset="test-asset", mode="check_receipts")
        with patch.object(web, "_youtube_channel_vault", return_value=SimpleNamespace(store=store)), \
                patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=False)
        send.assert_not_called()
        store.claim_upload.assert_not_called()
        html = handler._shorts_distribution_response.call_args.args[0]
        self.assertIn("posted-id", html)
        self.assertIn("접수 기록 없음", html)
        self.assertIn("timeout", html)

    def test_interrupted_receipts_check_original_video_and_container_without_posting(self):
        from content_engine.shorts_distribution import read_receipts
        store = Mock()
        store.read_upload.side_effect = [
            {"status": "uploading"}, {"video_id": "yt-id"}, {"status": "uploading"},
            {"status": "uploading", "instagram_container": "12345"},
        ]
        self.targets.pop("tiktok")
        youtube = Mock()
        youtube.get_video_status.return_value = SimpleNamespace(found=True, privacy_status="public",
                                                                upload_status="processed")
        instagram = Mock(instagram_user_id="ig")
        instagram.reel_status.return_value = "FINISHED"
        with patch("content_engine.shorts_distribution.upload_client", return_value=(youtube, store)), \
                patch("content_engine.shorts_distribution.InstagramClient.from_environment_or_oauth",
                      return_value=instagram):
            result = read_receipts(self.asset, self.targets, store)
        self.assertEqual(result["youtube"], {"state": "already_public", "id": "yt-id"})
        self.assertEqual(result["instagram"], {"state": "ready_to_publish", "id": "12345"})
        self.assertEqual(result["threads"]["state"], "check_provider")
        self.assertIn("전송 시작", result["threads"]["message"])
        instagram.reel_status.assert_called_once_with("12345")
        instagram.publish_reel.assert_not_called()
        youtube.upload_short.assert_not_called()
        store.claim_upload.assert_not_called()

    def test_threads_error_keeps_instagram_result_and_does_not_leak_details(self):
        from content_engine.threads_publisher import ThreadsAPIError
        draft, _ = prepare_review(self.asset, ["threads", "instagram"], self.targets, "제목", "", b"x" * 32,
                                  mode="public_selected")
        store = Mock()
        store.claim_upload.return_value = None
        error = ThreadsAPIError("private", stage="영상 처리", code="timeout")
        calls = {"threads": Mock(side_effect=error), "instagram": Mock(return_value="ig-id")}
        with patch("content_engine.shorts_distribution.destinations", return_value=calls):
            result = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        self.assertEqual(result["instagram"]["id"], "ig-id")
        self.assertNotIn("private", str(result))
        store.record_threads_error.assert_called_once_with(_upload_key(draft, "threads"), "영상 처리", "timeout")

    def test_public_review_does_not_silently_drop_a_disconnected_account(self):
        del self.targets["instagram"]
        handler = self.handler(asset="test-asset", title="오늘의 1분뉴스", mode="public")
        handler._handle_shorts_distribution(approve=False)
        self.assertEqual(handler._shorts_distribution_selection.call_args.args[1], 400)

    def test_retired_tiktok_modes_never_contact_the_provider(self):
        with patch("content_engine.shorts_distribution.TikTokClient") as client, \
                patch("content_engine.shorts_distribution.dispatch_review") as send:
            for mode in ("tiktok_status", "tiktok_resume", "tiktok_replacement", "tiktok_latest_status"):
                request = self.handler(asset="test-asset", mode=mode)
                request._handle_shorts_distribution(approve=False)
                self.assertEqual(request._shorts_distribution_selection.call_args.args[1], 400)
            client.assert_not_called()
            send.assert_not_called()

    def test_tiktok_status_checks_the_original_request_without_claiming_or_uploading(self):
        from content_engine.tiktok_publisher import TikTokDraftStatus

        store = Mock()
        target = self.targets["tiktok"]
        original, _ = prepare_review(self.asset, ["tiktok"], self.targets, "제목", "", b"x" * 32)
        store.read_upload.side_effect = lambda key: store.read_upload.return_value if key == _upload_key(original, "tiktok") else None
        store.read_upload.return_value = {"status": "uploading"}
        with patch("content_engine.shorts_distribution.TikTokClient") as client, \
                patch("content_engine.shorts_distribution.linked", return_value={"access_token": "token"}):
            result = lookup_tiktok_draft(self.asset, target, store, data_dir=self.asset.path.parent)
            self.assertEqual(result["state"], "missing_request_id")
            client.assert_not_called()
            store.read_upload.return_value["request_id"] = "v_inbox_file~v2.1"
            client.return_value.get_draft_status.return_value = TikTokDraftStatus("FAILED", "duration_check_failed", 0)
            result = lookup_tiktok_draft(self.asset, target, store, data_dir=self.asset.path.parent)
            self.assertEqual(result, {"state": "failed", "id": "v_inbox_file~v2.1", "reason": "duration_check_failed",
                                      "uploaded_bytes": 0})
            client.return_value.get_draft_status.assert_called_once_with("v_inbox_file~v2.1")
            client.return_value.send_video_draft.assert_not_called()
        store.claim_upload.assert_not_called()

    def test_direct_tiktok_review_requires_scope_privacy_and_consent_then_posts_once(self):
        from content_engine.tiktok_publisher import TikTokPublishResult
        self.targets.update(review_targets({"tiktok": {"account_id": "tt", "granted_scopes": "video.publish"}}))
        creator = {"creator_username": "creator", "creator_nickname": "닉네임",
                   "max_video_post_duration_sec": 90, "privacy_level_options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE"],
                   "duet_disabled": True}
        store = Mock()
        store.read_upload.return_value = None
        store.claim_upload.side_effect = [None, {"video_id": "post-id"}]
        with patch.dict("os.environ", {"TAK_AUTO_TIKTOK_AUDITED": "false"}), \
                patch("mutagen.mp4.MP4", return_value=SimpleNamespace(info=SimpleNamespace(length=73))), \
                patch("content_engine.shorts_distribution.linked", return_value={"access_token": "token"}), \
                patch("scripts.review_and_send_short.linked", return_value={"access_token": "token"}), \
                patch("content_engine.tiktok_publisher.TikTokClient.creator_info", return_value=creator), \
                patch("content_engine.tiktok_publisher.TikTokClient.publish_video") as post, \
                patch.object(web, "_youtube_channel_vault", return_value=SimpleNamespace(store=store)):
            review = self.handler(asset="test-asset", title="제목", target=["tiktok"], mode="public_selected")
            review._handle_shorts_distribution(approve=False)
            html = review._shorts_distribution_response.call_args.args[0]
            self.assertIn("나만 보기", html)
            self.assertNotIn("전체 공개", html)
            self.assertNotIn("듀엣", html)
            self.assertNotIn("YouTube", html)
            ticket = html.split('name="ticket" value="')[1].split('"')[0]
            form = dict(ticket=ticket, confirm="yes", tiktok_music="yes", tiktok_commercial="no")
            for privacy in ("", "PUBLIC_TO_EVERYONE"):
                handler = self.handler(**form, tiktok_privacy=privacy)
                handler._handle_shorts_distribution(approve=True)
                self.assertEqual(handler._shorts_distribution_selection.call_args.args[1], 400)
            post.assert_not_called()
            def publish(**kwargs):
                kwargs["on_initialized"]("request-id")
                return TikTokPublishResult("request-id", "post-id")
            post.side_effect = publish
            for _ in range(2):
                handler = self.handler(**form, tiktok_privacy="SELF_ONLY")
                handler._handle_shorts_distribution(approve=True)
                self.assertIn("post-id", handler._shorts_distribution_response.call_args.args[0])
            post.assert_called_once()
            self.assertTrue(post.call_args.kwargs["disable_duet"])
            store.record_tiktok_direct_request.assert_called_once()

    def test_manual_tiktok_record_never_sends_to_any_platform(self):
        from content_engine.shorts_distribution import manual_tiktok_key
        from scripts.review_and_send_short import digest
        url = "https://www.tiktok.com/@example/video/1234567890123456789"
        review = self.handler(asset="test-asset", title="제목", target=["youtube", "threads"],
                              mode="tiktok_record", manual_url=url)
        review._handle_shorts_distribution(approve=False)
        html = review._shorts_distribution_response.call_args.args[0]
        ticket = html.split('name="ticket" value="')[1].split('"')[0]
        store = Mock()
        with patch.object(web, "_youtube_channel_vault", return_value=SimpleNamespace(store=store)), \
                patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler = self.handler(ticket=ticket, confirm="yes")
            handler._handle_shorts_distribution(approve=True)
            send.assert_not_called()
            store.record_manual_tiktok.assert_called_once_with(manual_tiktok_key(digest(self.asset.path)), url.split("/")[-1])
            self.assertIn("중복 전송 차단", handler._shorts_distribution_response.call_args.args[0])

    def test_schedule_uses_korean_time_and_rejects_unsupported_channel(self):
        from content_engine.shorts_distribution_page import confirmation
        data = dict(mode="public_selected", scheduled_local="2099-01-15T09:07")
        draft, ticket = prepare_review(self.asset, ["youtube"], self.targets, "제목", "", b"x" * 32, **data)
        self.assertEqual(draft["publish_at"], "2099-01-15T00:07:00Z")
        self.assertIn("2099-01-15 09:07 한국 시간", confirmation(draft, ticket, "csrf"))
        with self.assertRaises(ValueError):
            prepare_review(self.asset, ["youtube", "threads"], self.targets, "제목", "", b"x" * 32, **data)
        with self.assertRaises(ValueError):
            prepare_review(self.asset, ["youtube"], self.targets, "제목", "", b"x" * 32,
                           mode="public_selected", scheduled_local="2000-01-01T09:07")
        store = Mock()
        store.claim_upload.return_value = {"video_id": "old"}
        send = Mock()
        with patch("content_engine.shorts_distribution.destinations", return_value={"youtube": send}):
            dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        send.assert_not_called()

    def test_legacy_tiktok_approval_ticket_cannot_send(self):
        _, ticket = prepare_review(self.asset, ["tiktok"], self.targets, "제목", "", web._LOCAL_CSRF_TOKEN.encode())
        handler = self.handler(ticket=ticket, confirm="yes")
        with patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=True)
        send.assert_not_called()
        self.assertEqual(handler._shorts_distribution_selection.call_args.args[1], 400)

    def test_receipt_lookup_refreshes_expired_access_and_checks_the_same_request(self):
        from content_engine.tiktok_publisher import TikTokAPIError, TikTokDraftStatus

        store = Mock()
        store.latest_tiktok_request.return_value = "original-receipt"
        with patch("content_engine.shorts_distribution.linked", return_value={"access_token": "expired"}), \
                patch("content_engine.shorts_distribution.open_social_token_vault") as vault, \
                patch("content_engine.shorts_distribution.TikTokClient") as client:
            vault.return_value.refresh_tiktok_access.return_value = "refreshed"
            client.return_value.get_draft_status.side_effect = [
                TikTokAPIError("expired", code="access_token_invalid"), TikTokDraftStatus("SEND_TO_USER_INBOX"),
            ]
            result = lookup_latest_tiktok_request(self.targets["tiktok"], store, data_dir=self.asset.path.parent)
            self.assertEqual(result["state"], "inbox_draft")
            self.assertEqual([c.args for c in client.return_value.get_draft_status.call_args_list],
                             [("original-receipt",), ("original-receipt",)])
            self.assertEqual(client.call_args.kwargs["access_token"], "refreshed")
            client.return_value.send_video_draft.assert_not_called()
            client.return_value.resume_video_draft.assert_not_called()

    def test_tiktok_resume_requires_stored_session_and_keeps_the_same_request(self):
        from datetime import datetime, timedelta, timezone
        from cryptography.fernet import Fernet
        from content_engine.tiktok_publisher import TikTokDraftStatus

        cipher = Fernet(Fernet.generate_key())
        url = "https://open-upload.tiktokapis.com/video/?upload_token=private"
        store = Mock()
        store.read_upload.return_value = {"status": "uploading", "request_id": "v_inbox_file~v2.1"}
        original, _ = prepare_review(self.asset, ["tiktok"], self.targets, "제목", "", b"x" * 32)
        store.read_upload.side_effect = lambda key: store.read_upload.return_value if key == _upload_key(original, "tiktok") else None
        target = self.targets["tiktok"]
        with patch("content_engine.shorts_distribution.TikTokClient") as client, \
                patch("content_engine.shorts_distribution._fernet", return_value=cipher), \
                patch("content_engine.shorts_distribution.linked", return_value={"access_token": "token"}):
            client.return_value.get_draft_status.return_value = TikTokDraftStatus("PROCESSING_UPLOAD", uploaded_bytes=0)
            client.return_value.resume_video_draft.return_value = "v_inbox_file~v2.1"
            result = lookup_tiktok_draft(self.asset, target, store, data_dir=self.asset.path.parent, resume=True)
            self.assertTrue(result["session_missing"])
            store.claim_tiktok_transfer.assert_not_called()
            store.read_upload.return_value.update(
                encrypted_upload_url=cipher.encrypt(url.encode()).decode(),
                upload_url_expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            )
            result = lookup_tiktok_draft(self.asset, target, store, data_dir=self.asset.path.parent, resume=True)
            self.assertEqual(result, {"state": "inbox_draft", "id": "v_inbox_file~v2.1"})
            client.return_value.resume_video_draft.assert_called_once_with(self.asset.path, "v_inbox_file~v2.1", url)
            client.return_value.send_video_draft.assert_not_called()
        store.claim_upload.assert_not_called()
        claim_key, _, lease_id = store.claim_tiktok_transfer.call_args.args
        store.release_tiktok_transfer.assert_called_once_with(claim_key, lease_id)

    def test_zero_byte_replacement_does_not_change_old_receipt_or_send_twice(self):
        from content_engine.tiktok_publisher import TikTokDraftStatus

        original, _ = prepare_review(self.asset, ["tiktok"], self.targets, "제목", "", b"x" * 32)
        replacement, _ = prepare_review(self.asset, ["tiktok"], self.targets, "제목", "", b"x" * 32,
                                        replacement_id="old-id")
        old_key = _upload_key(original, "tiktok")
        new_key = _upload_key(replacement, "tiktok")
        self.assertNotEqual(old_key, new_key)
        old_receipt = {"status": "uploading", "request_id": "old-id"}
        records = {old_key: old_receipt.copy()}
        store = Mock()
        store.read_upload.side_effect = records.get
        store.claim_upload.side_effect = records.get
        store.complete_upload.side_effect = lambda key, remote_id: records.update(
            {key: {"status": "uploaded", "video_id": remote_id}}
        )
        send = Mock(return_value="new-id")
        with patch("content_engine.shorts_distribution.destinations", return_value={"tiktok": send}), \
                patch("content_engine.shorts_distribution.linked", return_value={"access_token": "token"}), \
                patch("content_engine.shorts_distribution.TikTokClient") as client:
            client.return_value.get_draft_status.return_value = TikTokDraftStatus("PROCESSING_UPLOAD", uploaded_bytes=0)
            first = dispatch_review(replacement, self.asset.path, store, data_dir=self.asset.path.parent)
            repeat = dispatch_review(replacement, self.asset.path, store, data_dir=self.asset.path.parent)
            latest = lookup_tiktok_draft(self.asset, self.targets["tiktok"], store, data_dir=self.asset.path.parent)
        self.assertEqual(records[old_key], old_receipt)
        self.assertEqual((first["tiktok"]["id"], repeat["tiktok"]["id"], latest["id"]), ("new-id", "new-id", "new-id"))
        send.assert_called_once_with()

    def test_tiktok_dispatch_persists_provider_failure_without_releasing_the_claim(self):
        from cryptography.fernet import Fernet
        from content_engine.tiktok_publisher import TikTokPublishRejectedError

        draft, _ = prepare_review(self.asset, ["tiktok"], self.targets, "제목", "", b"x" * 32)
        store = Mock()
        store.claim_upload.return_value = None

        def target(*args, tiktok_initialized, **kwargs):
            def send():
                tiktok_initialized("v_inbox_file~v2.1", "https://open-upload.tiktokapis.com/video/?signature=private")
                raise TikTokPublishRejectedError("failed", code="file_format_check_failed")
            return {"tiktok": send}

        key_material = Fernet.generate_key()
        with patch.dict("os.environ", {"TAK_AUTO_OAUTH_ENCRYPTION_KEY": key_material.decode("ascii")}):
            with patch("content_engine.shorts_distribution.destinations", side_effect=target):
                result = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        key = store.claim_upload.call_args.args[0]
        store.record_upload_request.assert_called_once()
        recorded_key, request_id, encrypted, lease_id = store.record_upload_request.call_args.args
        self.assertEqual((recorded_key, request_id), (key, "v_inbox_file~v2.1"))
        self.assertNotIn("signature=private", encrypted)
        self.assertIn(b"signature=private", Fernet(key_material).decrypt(encrypted.encode("ascii")))
        store.record_upload_failure.assert_called_once_with(key, "file_format_check_failed", confirmed=True)
        store.release_tiktok_transfer.assert_called_once_with(key, lease_id)
        store.complete_upload.assert_not_called()
        self.assertEqual(result["tiktok"]["state"], "failed")

    def test_tiktok_can_retry_auth_rejection_only_after_reconnect_and_without_acceptance(self):
        self.targets["tiktok"]["connected_at"] = "2026-12-20T08:40:00+00:00"
        draft, _ = prepare_review(self.asset, ["tiktok"], self.targets, "제목", "", b"x" * 32)
        store = Mock()
        store.claim_upload.return_value = {"status": "uploading", "tiktok_error": "access_token_invalid"}
        store.claim_tiktok_auth_retry.side_effect = [False, True]
        send = Mock(return_value="v_inbox_file~v2.1")
        with patch("content_engine.shorts_distribution.destinations", return_value={"tiktok": send}):
            before = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
            send.assert_not_called()
            after = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
            store.claim_upload.return_value["request_id"] = "v_inbox_file~v2.1"
            dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        self.assertEqual(before["tiktok"]["state"], "check_provider")
        self.assertEqual(after["tiktok"]["state"], "inbox_draft")
        self.assertEqual(store.claim_tiktok_auth_retry.call_count, 2)
        send.assert_called_once_with()

    def test_public_dispatch_checks_existing_youtube_and_starts_new_posts_in_parallel(self):
        from threading import Barrier

        draft, _ = prepare_review(self.asset, [], self.targets, "제목", "", b"x" * 32, mode="public")
        barrier = Barrier(3, timeout=3)

        def finish(remote_id):
            barrier.wait()
            return remote_id

        from content_engine.shorts_distribution import _upload_key
        existing_key = _upload_key(draft, "youtube")
        store = Mock()
        store.claim_upload.side_effect = lambda key: {"video_id": "existing-youtube"} if key == existing_key else None
        calls = {"youtube": Mock(side_effect=finish),
                 "threads": Mock(side_effect=lambda: finish("new-thread")),
                 "instagram": Mock(side_effect=lambda **kwargs: finish("new-reel"))}
        with patch("content_engine.shorts_distribution.destinations", return_value=calls) as destinations:
            result = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        self.assertTrue(destinations.call_args.kwargs["public"])
        calls["youtube"].assert_called_once_with("existing-youtube")
        self.assertEqual(result["youtube"]["state"], "already_public")
        self.assertEqual(result["threads"]["id"], "new-thread")
        self.assertEqual(result["instagram"]["id"], "new-reel")

    def test_approval_requires_confirmation_and_exact_original_video(self):
        _, ticket = prepare_review(self.asset, ["youtube"], self.targets, "날짜 테스트 영상", "",
                                   web._LOCAL_CSRF_TOKEN.encode())
        with patch("content_engine.shorts_distribution.dispatch_review") as send:
            self.handler(ticket=ticket)._handle_shorts_distribution(approve=True)
            self.asset.path.write_bytes(b"modified")
            self.handler(ticket=ticket, confirm="yes")._handle_shorts_distribution(approve=True)
        send.assert_not_called()

    def test_verified_approval_calls_one_dispatch_without_network(self):
        targets = ["youtube", "threads", "instagram"]
        _, ticket = prepare_review(self.asset, targets, self.targets, "제목", "", web._LOCAL_CSRF_TOKEN.encode())
        with patch("content_engine.shorts_distribution.dispatch_review", return_value={}) as send:
            with patch.object(web, "_youtube_channel_vault"):
                self.handler(ticket=ticket, confirm="yes")._handle_shorts_distribution(approve=True)
        send.assert_called_once()
        self.assertEqual(set(send.call_args.args[0]["targets"]), set(targets))
        self.assertEqual(send.call_args.kwargs["data_dir"], web.DATA_DIR)

    def test_reconnected_account_requires_new_review(self):
        _, ticket = prepare_review(self.asset, ["youtube"], self.targets, "제목", "", web._LOCAL_CSRF_TOKEN.encode())
        self.targets["youtube"]["connected_at"] = "second"
        with self.assertRaisesRegex(ValueError, "변경"):
            open_review(ticket, web._LOCAL_CSRF_TOKEN.encode(), self.targets)

    def test_dispatch_uses_database_upload_keys_and_preserves_receipts(self):
        draft, _ = prepare_review(self.asset, ["threads", "tiktok"], self.targets, "제목", "", b"x" * 32)
        receipts = {}
        store = Mock()
        store.claim_upload.side_effect = receipts.get
        store.complete_upload.side_effect = lambda key, video_id: receipts.update({key: {"video_id": video_id}})
        calls = {"threads": Mock(return_value="post-id"), "tiktok": Mock(return_value="draft-id")}
        with patch("content_engine.shorts_distribution.destinations", return_value=calls):
            first = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
            second = dispatch_review(draft, self.asset.path, store, data_dir=self.asset.path.parent)
        self.assertEqual(len(receipts), 2)
        for key in receipts:
            self.assertRegex(key, r"^upload:[0-9a-f]{64}$")
        self.assertEqual(first["tiktok"]["state"], "inbox_draft")
        self.assertEqual(second["threads"], {"state": "already_sent", "id": "post-id"})
        for send in calls.values():
            send.assert_called_once_with()

    def test_private_media_registration_works_without_sharing_key(self):
        from content_engine.media_assets import MediaAssetError, MediaAssetStore

        payload = self.asset.path.read_bytes()
        store = MediaAssetStore(self.scratch.name, "", "https://example.com", allow_private_without_key=True)
        asset = store.save_stream(io.BytesIO(payload), len(payload), "private.mp4")
        self.assertEqual(store.get_asset(asset.asset_id).path.read_bytes(), payload)
        with self.assertRaises(MediaAssetError):
            store.signed_url(asset.asset_id)

    def test_json_form_review_matches_authenticated_browser(self):
        import json

        handler = self.handler()
        handler.headers.replace_header("Content-Type", "application/json")
        handler.headers["X-TAK-CSRF"] = web._LOCAL_CSRF_TOKEN
        body = json.dumps({"asset": ["test-asset"], "title": ["오늘의 1분뉴스"], "target": ["youtube"]}).encode()
        handler.headers.replace_header("Content-Length", str(len(body)))
        handler.rfile = io.BytesIO(body)
        with patch("content_engine.shorts_distribution.dispatch_review") as send:
            handler._handle_shorts_distribution(approve=False)
        send.assert_not_called()
        self.assertIn("선택한 플랫폼 승인 및 전송", handler._shorts_distribution_response.call_args.args[0])

    def test_dashboard_has_blog_and_shorts_with_one_review_csrf_field(self):
        html = web._page({}, [], distribution_configs=self.targets)
        self.assertIn("탁자동 대시보드", html)
        self.assertIn('id="blog-workspace"', html)
        self.assertIn('id="shorts-workspace"', html)
        self.assertIn("쇼츠 올리기", html)
        self.assertIn("TikTok 직접 게시 권한 연결", html)
        self.assertNotIn('name="target" value="tiktok"', html)
        self.assertIn('action="/perplexity/import"', html)
        review = html.split('action="/shorts-distribution/review"', 1)[1].split("</form>", 1)[0]
        self.assertEqual(review.count('name="_tak_csrf"'), 1)
        self.assertIn("게시 전 검토", review)
        self.assertNotIn("선택한 플랫폼 승인 및 전송", review)
