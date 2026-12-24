import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
from datetime import datetime, timedelta, timezone
import json
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
import re
import tempfile
import threading
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from unittest.mock import Mock, patch

from content_engine.publishing_queue import PublishUncertainError, PublishingQueue
from scripts import run_trend_content_mvp as app


class MediaAssetRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.data_dir = Path(self.temp_dir.name)
        self.environment = patch.dict("os.environ", {
            "TAK_WEB_USERNAME": "operator",
            "TAK_WEB_PASSWORD": "strong-test-password",
            "TAK_AUTO_MEDIA_SIGNING_KEY": "test-signing-key-that-is-at-least-32-chars",
            "TAK_AUTO_PUBLIC_URL": "https://tak-auto.example.test",
            "TAK_AUTO_DATA_BACKEND": "file",
            "TAK_AUTO_DRAFT_BACKEND": "file",
        }, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.data_dir_patch = patch.object(app, "DATA_DIR", self.data_dir)
        self.data_dir_patch.start()
        self.addCleanup(self.data_dir_patch.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.create_handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.auth = "Basic " + base64.b64encode(b"operator:strong-test-password").decode("ascii")

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_thumbnail_upload_requires_csrf_and_public_download_requires_signature(self):
        from io import BytesIO
        from PIL import Image

        video = b"\x00\x00\x00\x0cftypisomvideo-for-test"
        store = app._media_asset_store()
        asset = store.save_stream(BytesIO(video), len(video), "clip.mp4")
        signed_video = urlparse(store.signed_url(asset.asset_id))
        url = f"{self.base_url}{signed_video.path}?{signed_video.query}"
        with urlopen(Request(url, method="HEAD"), timeout=5) as response:
            self.assertEqual(response.headers["Content-Type"], "video/mp4")
            self.assertEqual(int(response.headers["Content-Length"]), len(video))
            self.assertEqual(response.read(), b"")
        png = BytesIO()
        Image.new("RGB", (720, 1280), "teal").save(png, "PNG")
        upload = self.base_url + "/shorts-distribution/cover-upload"
        headers = {"Origin": self.base_url, "Authorization": self.auth,
                   "Content-Type": "image/png", "X-Asset-ID": asset.asset_id}
        with self.assertRaises(HTTPError) as denied:
            urlopen(Request(upload, data=png.getvalue(), headers=headers), timeout=5)
        self.assertEqual(denied.exception.code, 403)
        denied.exception.close()
        headers["X-TAK-CSRF"] = app._LOCAL_CSRF_TOKEN
        with urlopen(Request(upload, data=png.getvalue(), headers=headers), timeout=5) as response:
            cover = json.load(response)["cover_id"]
        signed = urlparse(store.signed_url(asset.asset_id, cover_id=cover))
        with self.assertRaises(HTTPError) as unsigned:
            urlopen(self.base_url + signed.path, timeout=5)
        self.assertEqual(unsigned.exception.code, 404)
        unsigned.exception.close()
        public_url = f"{self.base_url}{signed.path}?{signed.query}"
        with urlopen(Request(public_url, method="HEAD"), timeout=5) as response:
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertEqual(response.read(), b"")
        with urlopen(public_url, timeout=5) as response:
            self.assertEqual(response.read(), store.cover_bytes(asset.asset_id, cover))

    def test_youtube_review_is_authenticated_and_can_preview_local_video(self):
        url = self.base_url + "/youtube-shorts"
        with self.assertRaises(HTTPError) as unauthorized:
            urlopen(url, timeout=5)
        self.assertEqual(unauthorized.exception.code, 401)
        unauthorized.exception.close()

        request = Request(url, headers={"Authorization": self.auth})
        with patch.object(app, "open_publishing_queue") as queue, patch.object(
            app, "SocialOAuthClient",
        ) as oauth:
            with urlopen(request, timeout=5) as response:
                html = response.read().decode("utf-8")
                self.assertIn("media-src 'self' blob:", response.headers["Content-Security-Policy"])
                self.assertIn("script-src 'nonce-", response.headers["Content-Security-Policy"])
            queue.assert_not_called()
            oauth.assert_not_called()
        self.assertIn("유튜브 쇼츠 준비", html)
        self.assertIn("첫 업로드 공개 범위 · 비공개", html)
        self.assertIn('id="shorts-video" controls', html)
        self.assertNotIn("/queue/approve", html)

    def test_daily_news_status_reads_only_the_current_day_after_workflow_auth(self):
        today = datetime.now(app.KST).date()
        url = self.base_url + "/internal/daily-news/review-status?date="
        store = SimpleNamespace(today=Mock(return_value=None))
        token = "Bearer review-workflow"
        request = Request(url + today.isoformat(), headers={"Authorization": token})
        with patch("content_engine.scheduled_news_upload.authorize_workflow",
                   side_effect=lambda header, **_: header == token) as authorize, \
                patch.object(app, "_daily_news_review_store", return_value=store):
            with self.assertRaises(HTTPError) as denied:
                urlopen(url + today.isoformat(), timeout=5)
            self.assertEqual(denied.exception.code, 403)
            denied.exception.close()
            old_day = Request(url + (today - timedelta(days=1)).isoformat(), headers={"Authorization": token})
            with self.assertRaises(HTTPError) as stale:
                urlopen(old_day, timeout=5)
            self.assertEqual(stale.exception.code, 400)
            stale.exception.close()
            store.today.assert_not_called()
            with urlopen(request, timeout=5) as response:
                self.assertEqual(json.load(response), {"status": "review_pending", "date": today.isoformat()})
            store.today.return_value = {
                "date": today.isoformat(), "asset_id": "a" * 32, "article_count": 5, "size_bytes": 4000,
            }
            with urlopen(request, timeout=5) as response:
                self.assertEqual(json.load(response), {
                    "status": "review_ready", "date": today.isoformat(), "asset_id": "a" * 32, "article_count": 5,
                })
        self.assertTrue(all(call.kwargs["audience"] == "tak-auto-daily-news-review" for call in authorize.call_args_list))
        self.assertEqual([call.args for call in store.today.call_args_list], [(today,), (today,)])

    def test_youtube_upload_uses_reviewed_bytes_and_claims_private_upload_once(self):
        clip = b"\x00\x00\x00\x0cftypisomvideo-for-test"
        channel = {"account_id": "channel", "connected_at": "first",
                   "refresh_token": "token", "granted_scopes": "https://www.googleapis.com/auth/youtube.upload"}
        attempts = {}
        def claim(key):
            if key in attempts:
                return attempts[key]
            attempts[key] = {"status": "uploading"}
        def complete(key, video_id):
            attempts[key] = {"status": "uploaded", "video_id": video_id}
        vault = SimpleNamespace(get=lambda platform: channel,
                                store=SimpleNamespace(claim_upload=claim, complete_upload=complete))
        def post(path, data, content_type, csrf=app._LOCAL_CSRF_TOKEN):
            request = Request(self.base_url + "/youtube-shorts/" + path, data=data, headers={
                "Authorization": self.auth, "X-TAK-CSRF": csrf, "Origin": self.base_url,
                "Content-Type": content_type,
            })
            with urlopen(request, timeout=5) as response:
                return json.load(response)

        with patch.object(app, "_youtube_channel_vault", return_value=vault), patch.object(
            app, "setup_status", return_value={"ready": True},
        ), patch.object(app, "YouTubeClient") as client, patch.dict("os.environ", {
            "YOUTUBE_OAUTH_CLIENT_ID": "test-client", "YOUTUBE_OAUTH_CLIENT_SECRET": "test-secret",
        }):
            client.return_value.upload_short.return_value = SimpleNamespace(video_id="private-video")
            fields = json.dumps({"title": "검토 영상", "description": "설명",
                                 "digest": hashlib.sha256(clip).hexdigest(), "size": len(clip)}).encode()
            review = post("review", fields, "application/json")
            ticket = review["ticket"].encode() + b"\n"
            client.assert_not_called()
            for data, token, status in ((ticket + clip, "wrong", 403),
                                        (b"forged\n" + clip, app._LOCAL_CSRF_TOKEN, 400),
                                        (ticket + clip[:-1] + b"x", app._LOCAL_CSRF_TOKEN, 400)):
                with self.assertRaises(HTTPError) as denied:
                    post("approve", data, "application/octet-stream", token)
                self.assertEqual(denied.exception.code, status)
                denied.exception.close()
            self.assertEqual(attempts, {})
            first = post("approve", ticket + clip, "application/octet-stream")
            repeated = post("approve", ticket + clip, "application/octet-stream")
            self.assertEqual(first, repeated)
            self.assertEqual(first, {"video_id": "private-video", "visibility": "private"})
        client.return_value.upload_short.assert_called_once()
        self.assertEqual(client.return_value.upload_short.call_args.kwargs["privacy_status"], "private")
        self.assertTrue(review["description"].endswith("https://blog.naver.com/tmong2"))
        self.assertEqual(client.return_value.upload_short.call_args.kwargs["description"], review["description"])

    def test_draft_backup_preflight_checks_restore_without_starting_services(self):
        source = self.data_dir / "backup.json"
        original = '[{"keyword":"비공개 초안","blog":{}}]\n'.encode("utf-8")
        source.write_bytes(original)
        output = StringIO()
        with patch.object(app, "start_scheduler") as scheduler, patch.object(
            app, "_postgres_drafts",
        ) as open_drafts, redirect_stdout(output):
            self.assertEqual(app.main(["--check-draft-backup", str(source)]), 0)
            self.assertEqual(json.loads(output.getvalue()), {
                "draft_count": 1, "sha256": hashlib.sha256(original).hexdigest(),
            })
            scheduler.assert_not_called()
            open_drafts.assert_not_called()
        self.assertEqual(source.read_bytes(), original)

        for invalid in (
            b'[]',
            b'[{"keyword":"test","blog":{},"shorts":[1]}]',
            b'[{"keyword":"test","blog":{},"value":NaN}]',
        ):
            with self.subTest(invalid=invalid), redirect_stderr(StringIO()):
                source.write_bytes(invalid)
                with self.assertRaises(SystemExit) as rejected:
                    app.main(["--check-draft-backup", str(source)])
                self.assertEqual(rejected.exception.code, 1)

    def test_draft_backup_requires_auth_and_downloads_the_original_utf8_json(self):
        source = self.data_dir / "previews.json"
        original = '[{"title":"검토한 초안","edited_body":"수정 본문"}]\n'.encode("utf-8")
        source.write_bytes(original)
        url = self.base_url + "/previews/backup"
        with patch.object(app, "PREVIEW_PATH", source), \
                patch.object(app, "open_publishing_queue") as open_queue:
            with self.assertRaises(HTTPError) as unauthorized:
                urlopen(url, timeout=5)
            self.assertEqual(unauthorized.exception.code, 401)
            unauthorized.exception.close()

            request = Request(url, headers={"Authorization": self.auth})
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.headers["Content-Disposition"], 'attachment; filename="tak_auto_content_previews.json"')
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(response.read(), original)
            open_queue.assert_not_called()
        self.assertEqual(source.read_bytes(), original)

    def test_draft_backup_rejects_missing_or_invalid_source(self):
        source = self.data_dir / "previews.json"
        request = Request(self.base_url + "/previews/backup", headers={"Authorization": self.auth})
        with patch.object(app, "PREVIEW_PATH", source):
            with self.assertRaises(HTTPError) as missing:
                urlopen(request, timeout=5)
            self.assertEqual(missing.exception.code, 404)
            missing.exception.close()
            source.write_text('{"unexpected":"broken data"}', encoding="utf-8")
            with self.assertRaises(HTTPError) as invalid:
                urlopen(request, timeout=5)
            self.assertEqual(invalid.exception.code, 409)
            self.assertNotIn(b"broken data", invalid.exception.read())
            invalid.exception.close()

    def test_previews_backup_and_restore_use_postgres_document_store_by_default(self):
        preview_path = self.data_dir / "postgres-backed-previews.json"
        backup = [{"keyword": "클라우드 초안", "blog": {"title": "제목", "body": "원고"}}]
        backup_url = self.base_url + "/previews/backup"
        restore_url = self.base_url + "/previews/restore"
        with patch.dict("os.environ", {
            "TAK_AUTO_DATA_BACKEND": "postgres", "TAK_AUTO_DRAFT_BACKEND": "file",
        }), patch.object(app, "PREVIEW_PATH", preview_path), patch.object(app, "_document_store") as documents:
            documents.return_value.read.return_value = backup
            download = Request(backup_url, headers={"Authorization": self.auth})
            with urlopen(download, timeout=5) as response:
                self.assertEqual(json.load(response), backup)
            documents.return_value.read.return_value = []
            request = Request(
                restore_url,
                data=json.dumps(backup, ensure_ascii=False).encode("utf-8"),
                headers={"Authorization": self.auth, "Content-Type": "application/json",
                         "Origin": "https://tak-auto.example.test"},
            )
            with urlopen(request, timeout=5) as response:
                self.assertEqual(json.load(response), {"restored": 1})
            documents.return_value.write.assert_called_once_with("previews", backup)
        self.assertFalse(preview_path.exists())

    def test_draft_merge_uses_shared_postgres_documents_without_overwriting_existing(self):
        preview_path = self.data_dir / "postgres-backed-previews.json"
        current = [{"keyword": "노2 원고", "blog": {"title": "기존", "body": "보존"}}]
        laptop_one = {"keyword": "노1 원고", "blog": {"title": "확정", "body": "추가"},
                      "manual_edited_at": "2026-11-30T09:00:00Z"}
        request = Request(
            self.base_url + "/previews/restore?merge=1",
            data=json.dumps([current[0], laptop_one], ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": self.auth, "Content-Type": "application/json",
                     "Origin": "https://tak-auto.example.test"},
        )
        with patch.dict("os.environ", {
            "TAK_AUTO_DATA_BACKEND": "postgres", "TAK_AUTO_DRAFT_BACKEND": "file",
        }), patch.object(app, "PREVIEW_PATH", preview_path), patch.object(app, "_document_store") as documents:
            documents.return_value.read.return_value = current
            with urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 201)
                self.assertEqual(json.load(response), {"restored": 1, "unchanged": 1})
            documents.return_value.write.assert_called_once_with("previews", [current[0], laptop_one])
        self.assertFalse(preview_path.exists())

    def test_draft_restore_round_trip_preserves_review_history_and_refuses_overwrite(self):
        source = self.data_dir / "previews.json"
        backup = [{
            "keyword": "복구할 주제",
            "blog": {"title": "수정한 제목", "body": "원고"},
            "editorial_history": [{"revision_id": "rev-1", "before": "이전", "after": "이후"}],
        }]
        request = Request(
            self.base_url + "/previews/restore",
            data=json.dumps(backup, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": self.auth, "Content-Type": "application/json",
                     "Origin": "https://tak-auto.example.test"},
        )
        with patch.object(app, "PREVIEW_PATH", source), \
                patch.object(app, "open_publishing_queue") as open_queue:
            with urlopen(request, timeout=5) as reply:
                self.assertEqual(reply.status, 201)
                self.assertEqual(json.load(reply), {"restored": 1})
            download = Request(self.base_url + "/previews/backup", headers={"Authorization": self.auth})
            with urlopen(download, timeout=5) as reply:
                self.assertEqual(json.load(reply), backup)
            previous = source.read_bytes()
            with self.assertRaises(HTTPError) as exists:
                urlopen(request, timeout=5)
            self.assertEqual(exists.exception.code, 409)
            exists.exception.close()
            self.assertEqual(source.read_bytes(), previous)
            open_queue.assert_not_called()

    def test_draft_restore_merge_keeps_existing_reviewed_copy_and_distinct_imports(self):
        source = self.data_dir / "previews.json"
        reviewed = {
            "keyword": "같은 주제", "source_urls": ["https://example.com/news"],
            "blog": {"title": "검토본", "body": "사람이 고친 본문"},
            "manual_edited_at": "2026-11-30T09:00:00Z",
        }
        incoming = {"keyword": "같은 주제", "source_urls": ["https://example.com/news"],
                    "blog": {"title": "새 초안", "body": "별도 내용"}}
        source.write_text(json.dumps([reviewed], ensure_ascii=False), encoding="utf-8")
        request = Request(
            self.base_url + "/previews/restore?merge=1",
            data=json.dumps([reviewed, incoming], ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": self.auth, "Content-Type": "application/json",
                     "Origin": "https://tak-auto.example.test"},
        )
        with patch.object(app, "PREVIEW_PATH", source):
            with urlopen(request, timeout=5) as reply:
                self.assertEqual(json.load(reply), {"restored": 1, "unchanged": 1})
            self.assertEqual(json.loads(source.read_text(encoding="utf-8")), [reviewed, incoming])
            previous = source.read_bytes()
            with urlopen(request, timeout=5) as reply:
                self.assertEqual(json.load(reply), {"restored": 0, "unchanged": 2})
            self.assertEqual(source.read_bytes(), previous)

    def test_draft_restore_rejects_unauthorized_and_malformed_input(self):
        source = self.data_dir / "previews.json"
        valid_shape_bad_render = b'[{"keyword":"broken","blog":{},"shorts":[1]}]'
        url = self.base_url + "/previews/restore"
        valid_origin = "https://tak-auto.example.test"
        common = {"Authorization": self.auth, "Content-Type": "application/json", "Origin": valid_origin}
        cases = (
            (401, b"", {"Origin": valid_origin}),
            (403, b"", {**common, "Origin": "https://wrong.example.test"}),
            (400, b'{"not":"a backup"}', common),
            (400, valid_shape_bad_render, common),
        )
        with patch.object(app, "PREVIEW_PATH", source):
            for expected, body, headers in cases:
                with self.subTest(status=expected):
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(Request(url, data=body, headers=headers), timeout=5)
                    self.assertEqual(rejected.exception.code, expected)
                    rejected.exception.close()
                    self.assertFalse(source.exists())

    def _upload(self, *, authorization=True, origin="https://tak-auto.example.test",
                content_type="video/mp4", body=None):
        payload = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 128 if body is None else body
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(payload)),
            "Origin": origin,
            "X-Asset-Filename": "approved.mp4",
        }
        if authorization:
            headers["Authorization"] = self.auth
        request = Request(self.base_url + "/media/assets/upload", data=payload, headers=headers, method="POST")
        return payload, request

    def test_closing_unpublished_requires_auth_same_origin_and_confirmation(self):
        path = self.data_dir / "queue.json"
        queue = PublishingQueue(path)
        now = datetime.now(timezone.utc)
        item = queue.enqueue_approved(
            content_id="review-job", platform="threads", payload={"body": "문안"},
            scheduled_at=now + timedelta(seconds=10), approved_by="operator", now=now,
        )

        def uncertain(*_args):
            raise PublishUncertainError("response lost")

        queue.run_due(uncertain, enabled=True, now=now + timedelta(seconds=11))

        def post(confirmed="yes", *, auth=self.auth, origin="https://tak-auto.example.test"):
            headers = {"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"}
            if auth:
                headers["Authorization"] = auth
            data = urlencode({"item_id": item["id"], "confirmed_unpublished": confirmed}).encode()
            body = data if auth and origin == "https://tak-auto.example.test" else b""
            request = Request(self.base_url + "/queue/close-unpublished", data=body, headers=headers)
            with urlopen(request, timeout=5) as response:
                return response.status

        with patch.object(app, "QUEUE_PATH", path), patch.object(app, "TREND_PATH", self.data_dir / "trends.json"), \
                patch.object(app, "PREVIEW_PATH", self.data_dir / "previews.json"):
            for expected, kwargs in ((401, {"auth": ""}), (403, {"origin": "https://wrong.example.test"}),
                                     (400, {"confirmed": ""})):
                with self.subTest(expected=expected):
                    with self.assertRaises(HTTPError) as caught:
                        post(**kwargs)
                    self.assertEqual(caught.exception.code, expected)
                    caught.exception.close()
                    self.assertEqual(queue.snapshot()["items"][0]["status"], "needs_review")
            self.assertEqual(post(), 200)

        saved = queue.snapshot()["items"][0]
        self.assertEqual(saved["status"], "rejected")
        self.assertEqual(saved["last_review"]["reviewed_by"], "operator")

    def test_authenticated_upload_and_signed_public_get_work_end_to_end(self):
        payload, request = self._upload()
        with urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
        self.assertEqual(result["filename"], "approved.mp4")
        self.assertEqual(result["size_bytes"], len(payload))
        signed_url = app._media_asset_store().signed_url(result["asset_id"])
        parsed = urlparse(signed_url)
        public_request = Request(self.base_url + parsed.path + "?" + parsed.query)
        with urlopen(public_request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Content-Type"), "video/mp4")
            self.assertEqual(response.read(), payload)

    def test_mp4_backup_requires_login_and_preserves_original_bytes(self):
        payload, upload = self._upload()
        with urlopen(upload, timeout=5) as response:
            asset_id = json.load(response)["asset_id"]
        url = self.base_url + "/media/backup/" + asset_id
        for headers in ({}, {"Authorization": "Basic invalid"}):
            with self.subTest(headers=headers), self.assertRaises(HTTPError) as unauthorized:
                urlopen(Request(url, headers=headers), timeout=5)
            with unauthorized.exception as response:
                self.assertEqual(response.code, 401)
        headers = {"Authorization": self.auth}
        with urlopen(Request(url, headers=headers), timeout=5) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
            self.assertIn("approved.mp4", response.headers["Content-Disposition"])
            self.assertEqual(response.headers["X-Asset-SHA256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(response.read(), payload)
        with urlopen(Request(url, headers=dict(headers, Range="bytes=4-7")), timeout=5) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.read(), b"ftyp")
        with urlopen(Request(self.base_url + "/", headers=headers), timeout=5) as response:
            self.assertIn(f'href="/media/backup/{asset_id}"', response.read().decode("utf-8"))

    def test_mp4_backup_manifest_distinguishes_legacy_and_rejects_changed_upload(self):
        payload, upload = self._upload()
        with urlopen(upload, timeout=5) as response:
            metadata = json.load(response)
        asset_id = metadata["asset_id"]
        expected = hashlib.sha256(payload).hexdigest()
        self.assertEqual(metadata["sha256"], expected)
        store = app._media_asset_store()
        asset = store.get_asset(asset_id)
        url = self.base_url + f"/media/backup/{asset_id}"
        headers = {"Authorization": self.auth}
        manifest = Request(url + "?manifest=1", headers=headers)
        with urlopen(manifest, timeout=5) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(json.load(response), dict(metadata, sha256_source="upload"))

        changed = payload[:-1] + b"x"
        asset.path.write_bytes(changed)
        for request in (manifest, Request(url, headers=headers)):
            with self.assertRaises(HTTPError) as mismatch:
                urlopen(request, timeout=5)
            with mismatch.exception as response:
                self.assertEqual(response.code, 409)

        index = json.loads(store.index_path.read_text(encoding="utf-8"))
        del index[0]["sha256"]
        store.index_path.write_text(json.dumps(index), encoding="utf-8")
        with urlopen(manifest, timeout=5) as response:
            legacy = json.load(response)
            self.assertEqual(legacy["sha256_source"], "current-file")
            self.assertEqual(legacy["sha256"], hashlib.sha256(changed).hexdigest())

    def test_dashboard_uses_a_nonce_scoped_script_policy(self):
        request = Request(self.base_url + "/", headers={"Authorization": self.auth})
        with urlopen(request, timeout=5) as response:
            policy = response.headers.get("Content-Security-Policy", "")
            permissions_policy = response.headers.get("Permissions-Policy", "")
            body = response.read().decode("utf-8")
        nonce_match = re.search(r"script-src 'nonce-([^']+)'", policy)
        self.assertIsNotNone(nonce_match)
        self.assertIn(f'<script nonce="{nonce_match.group(1)}">', body)
        self.assertIn("object-src 'none'", policy)
        self.assertIn("base-uri 'none'", policy)
        self.assertNotIn("script-src 'unsafe-inline'", policy)
        self.assertEqual(permissions_policy, "camera=(), geolocation=(), microphone=()")
        second_request = Request(self.base_url + "/", headers={"Authorization": self.auth})
        with urlopen(second_request, timeout=5) as response:
            second_policy = response.headers.get("Content-Security-Policy", "")
        second_nonce_match = re.search(r"script-src 'nonce-([^']+)'", second_policy)
        self.assertIsNotNone(second_nonce_match)
        self.assertNotEqual(nonce_match.group(1), second_nonce_match.group(1))

    def test_concurrent_ai_action_is_rejected_before_a_second_provider_call(self):
        provider_started = threading.Event()
        release_provider = threading.Event()
        provider_calls = []

        def discover(provider):
            provider_calls.append(provider)
            provider_started.set()
            if not release_provider.wait(timeout=5):
                raise TimeoutError("test provider release timed out")
            return SimpleNamespace(to_dict=lambda: {"trends": []})

        with ExitStack() as stack:
            stack.enter_context(patch.object(app, "TREND_PATH", self.data_dir / "trends.json"))
            stack.enter_context(patch.object(app, "PREVIEW_PATH", self.data_dir / "previews.json"))
            stack.enter_context(patch.object(app, "QUEUE_PATH", self.data_dir / "queue.json"))
            stack.enter_context(patch.object(app.PerplexityResearchProvider, "from_environment", return_value=object()))
            stack.enter_context(patch.object(app, "discover_trends", side_effect=discover))
            stack.enter_context(patch.object(app, "_page", side_effect=lambda report, previews, error="", *args, **kwargs: error or "ok"))

            def post_discover():
                connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
                connection.request("POST", "/discover", body=b"", headers={
                    "Authorization": self.auth,
                    "Origin": "https://tak-auto.example.test",
                    "Host": f"127.0.0.1:{self.server.server_address[1]}",
                    "X-Forwarded-Proto": "http",
                    "Content-Type": "application/x-www-form-urlencoded",
                })
                response = connection.getresponse()
                result = response.status, response.read().decode("utf-8")
                connection.close()
                return result

            first_result = []
            first_request = threading.Thread(target=lambda: first_result.append(post_discover()), daemon=True)
            first_request.start()
            try:
                self.assertTrue(provider_started.wait(timeout=3))
                duplicate_status, duplicate_body = post_discover()
                self.assertEqual(duplicate_status, 429)
                self.assertIn("다른 AI 요청이 진행 중입니다", duplicate_body)
            finally:
                release_provider.set()
                first_request.join(timeout=5)
            self.assertFalse(first_request.is_alive())
            self.assertEqual(first_result[0][0], 200)
            self.assertEqual(len(provider_calls), 1)
            retry_status, _ = post_discover()
            self.assertEqual(retry_status, 200)
            self.assertEqual(len(provider_calls), 2)

    def test_signed_public_media_supports_http_range_requests(self):
        _, request = self._upload()
        with urlopen(request, timeout=5) as response:
            asset_id = json.loads(response.read().decode("utf-8"))["asset_id"]
        parsed = urlparse(app._media_asset_store().signed_url(asset_id))
        ranged = Request(
            self.base_url + parsed.path + "?" + parsed.query,
            headers={"Range": "bytes=0-7"},
        )
        with urlopen(ranged, timeout=5) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.headers.get("Content-Range").split(" ")[0], "bytes")
            self.assertEqual(len(response.read()), 8)

    def test_upload_requires_basic_auth_and_same_origin(self):
        # Keep rejected requests bodyless because the server intentionally closes
        # the connection before reading an unauthorized upload body.
        _, unauthorized = self._upload(authorization=False, body=b"")
        with self.assertRaises(HTTPError) as auth_error:
            urlopen(unauthorized, timeout=5)
        self.assertEqual(auth_error.exception.code, 401)
        _, cross_origin = self._upload(origin="https://attacker.example", body=b"")
        with self.assertRaises(HTTPError) as origin_error:
            urlopen(cross_origin, timeout=5)
        self.assertEqual(origin_error.exception.code, 403)

    def test_video_upload_without_origin_requires_the_page_token(self):
        for origin, token, expected in ((None, None, 403), (None, "wrong", 403),
                                        ("https://other.example", app._LOCAL_CSRF_TOKEN, 403),
                                        (None, app._LOCAL_CSRF_TOKEN, 200),
                                        ("null", app._LOCAL_CSRF_TOKEN, 200)):
            with self.subTest(origin=origin, expected=expected):
                payload, request = self._upload()
                if origin is None:
                    request.remove_header("Origin")
                else:
                    request.add_header("Origin", origin)
                if token:
                    request.add_header("X-TAK-CSRF", token)
                if expected == 403:
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(request, timeout=5)
                    self.assertEqual(rejected.exception.code, expected)
                    rejected.exception.close()
                else:
                    with urlopen(request, timeout=5) as response:
                        asset = app._media_asset_store().get_asset(json.load(response)["asset_id"])
                    self.assertEqual(asset.path.read_bytes(), payload)

    def test_upload_rejects_wrong_content_type(self):
        # This route rejects the content type before reading the body. Keep this
        # negative request bodyless so Windows does not reset the loopback socket
        # while the server closes a connection with unread upload bytes.
        _, request = self._upload(content_type="application/octet-stream", body=b"")
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=5)
        self.assertEqual(error.exception.code, 415)

    def test_public_media_url_rejects_tampered_signature(self):
        _, request = self._upload()
        with urlopen(request, timeout=5) as response:
            asset_id = json.loads(response.read().decode("utf-8"))["asset_id"]
        parsed = urlparse(app._media_asset_store().signed_url(asset_id))
        tampered_query = parsed.query.replace("signature=", "signature=0")
        tampered = Request(self.base_url + parsed.path + "?" + tampered_query)
        with self.assertRaises(HTTPError) as error:
            urlopen(tampered, timeout=5)
        self.assertEqual(error.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
