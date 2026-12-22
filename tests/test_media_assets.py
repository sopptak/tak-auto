from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


from content_engine.media_assets import MIN_REMAINING_MEDIA_BYTES, MediaAssetError, MediaAssetStore, is_public_https_origin

from scripts import restore_media_backup



def mp4_bytes():
    return b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


class MediaAssetStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = MediaAssetStore(
            Path(self.temp_dir.name), "test-signing-key-that-is-at-least-32-chars",
            "https://tak-auto.example.test",
        )

    def test_saves_mp4_and_lists_metadata_without_exposing_filesystem_path(self):
        payload = mp4_bytes()
        asset = self.store.save_stream(io.BytesIO(payload), len(payload), "../../approved.mp4")
        self.assertEqual(asset.filename, "approved.mp4")
        self.assertEqual(asset.path.read_bytes(), payload)
        if os.name == "posix":
            self.assertEqual(self.store.index_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(asset.path.stat().st_mode & 0o777, 0o600)
        public = self.store.list_assets()[0].to_public_dict()
        self.assertEqual(public["asset_id"], asset.asset_id)
        self.assertNotIn("path", public)

    def test_cover_is_bound_to_video_and_uses_a_separate_expiring_signature(self):
        from PIL import Image

        payload = mp4_bytes()
        asset = self.store.save_stream(io.BytesIO(payload), len(payload), "approved.mp4")
        png = io.BytesIO()
        Image.new("RGB", (720, 1280), "navy").save(png, format="PNG")
        cover = self.store.save_cover(asset.asset_id, png.getvalue())
        params = parse_qs(urlsplit(self.store.signed_url(asset.asset_id, cover_id=cover, now=1000)).query)
        expires, signature = params["expires"][0], params["signature"][0]
        image = self.store.resolve_signed(asset.asset_id, expires, signature, cover_id=cover, now=1001)
        self.assertTrue(image.startswith(b"\xff\xd8"))
        for request in ({"now": 1001}, {"now": int(expires), "cover_id": cover}):
            with self.assertRaises(MediaAssetError):
                self.store.resolve_signed(asset.asset_id, expires, signature, **request)
        with self.assertRaises(MediaAssetError):
            self.store.save_cover(asset.asset_id, b"not an image")

    def test_rejects_non_mp4_and_removes_partial_file(self):
        payload = b"this is not a video file"
        with self.assertRaisesRegex(MediaAssetError, "MP4 컨테이너"):
            self.store.save_stream(io.BytesIO(payload), len(payload), "bad.mp4")
        self.assertEqual(self.store.list_assets(), [])
        self.assertEqual(list(self.store.asset_dir.glob("*.mp4")), [])

    def test_rejects_non_mp4_extension_and_size_mismatch(self):
        payload = mp4_bytes()
        with self.assertRaisesRegex(MediaAssetError, "MP4 파일만"):
            self.store.save_stream(io.BytesIO(payload), len(payload), "video.mov")
        with self.assertRaisesRegex(MediaAssetError, "길이가 Content-Length"):
            self.store.save_stream(io.BytesIO(payload[:-1]), len(payload), "video.mp4")


    def test_upload_reserves_disk_headroom_before_reading_or_writing(self):
        payload = mp4_bytes()
        stream = io.BytesIO(payload)
        low_space = SimpleNamespace(
            total=1024**3, used=1024**3,
            free=MIN_REMAINING_MEDIA_BYTES + len(payload) - 1,
        )
        with patch("content_engine.media_assets.shutil.disk_usage", return_value=low_space):
            with self.assertRaisesRegex(OSError, "insufficient media storage"):
                self.store.save_stream(stream, len(payload), "approved.mp4")
        self.assertEqual(stream.tell(), 0)
        self.assertEqual(self.store.list_assets(), [])
        self.assertEqual(list(self.store.asset_dir.iterdir()), [])

    def test_upload_can_use_exactly_the_space_above_reserved_headroom(self):
        payload = mp4_bytes()
        enough_space = SimpleNamespace(
            total=1024**3, used=1024**3,
            free=MIN_REMAINING_MEDIA_BYTES + len(payload),
        )
        with patch("content_engine.media_assets.shutil.disk_usage", return_value=enough_space):
            asset = self.store.save_stream(io.BytesIO(payload), len(payload), "approved.mp4")
        self.assertEqual(asset.path.read_bytes(), payload)

    def test_malformed_signature_is_rejected_before_asset_lookup(self):
        for signature in ("한글", "é" * 64, "0" * 63, "g" * 64, None, b"0" * 64):
            with self.subTest(signature=signature):
                with patch.object(self.store, "get_asset") as lookup:
                    with self.assertRaisesRegex(MediaAssetError, "서명"):
                        self.store.resolve_signed("a" * 32, "4600", signature, now=2000)
                    lookup.assert_not_called()

    def test_offline_restore_preserves_asset_id_and_rejects_changed_file(self):
        payload = mp4_bytes()
        asset = self.store.save_stream(io.BytesIO(payload), len(payload), "approved.mp4")
        source_dir = Path(self.temp_dir.name)
        manifest = source_dir / "verification.json"
        manifest.write_text(json.dumps(dict(asset.to_public_dict(), sha256_source="current-file")), encoding="utf-8")
        destination = source_dir / "restored"
        destination.mkdir()
        arguments = ["--data-dir", str(destination), "--manifest", str(manifest), "--video", str(asset.path)]
        with patch.dict(os.environ, {"TAK_AUTO_MEDIA_SIGNING_KEY": self.store.signing_key}):
            for created in (True, False):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(restore_media_backup.main(arguments), 0)
                self.assertEqual(json.loads(output.getvalue()), {
                    "asset_id": asset.asset_id, "sha256": asset.sha256, "restored": created,
                })
            changed = source_dir / "changed.mp4"
            changed.write_bytes(payload[:-1] + b"x")
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as rejected:
                restore_media_backup.main([*arguments[:-1], str(changed)])
            self.assertEqual(rejected.exception.code, 1)

        store = MediaAssetStore(destination, self.store.signing_key, self.store.public_url)
        restored = store.get_asset(asset.asset_id)
        self.assertEqual(restored.sha256_source, "current-file")
        self.assertEqual(restored.path.read_bytes(), payload)
        self.assertEqual(store.signed_url(restored.asset_id, now=1000), self.store.signed_url(asset.asset_id, now=1000))
        self.assertEqual(list(store.asset_dir.iterdir()), [restored.path])


    def test_signed_url_resolves_only_with_matching_signature_and_expiry(self):
        payload = mp4_bytes()
        asset = self.store.save_stream(io.BytesIO(payload), len(payload), "approved.mp4")
        url = self.store.signed_url(asset.asset_id, ttl_seconds=3600, now=1000)
        self.assertIn("/media/assets/" + asset.asset_id, url)
        self.assertEqual(self.store.resolve_signed(asset.asset_id, "4600", url.split("signature=")[1], now=2000), asset)
        with self.assertRaisesRegex(MediaAssetError, "서명"):
            self.store.resolve_signed(asset.asset_id, "4600", "0" * 64, now=2000)
        with self.assertRaisesRegex(MediaAssetError, "만료"):
            self.store.resolve_signed(asset.asset_id, "1500", url.split("signature=")[1], now=2000)

    def test_rejects_path_traversal_and_expired_or_excessive_ttl(self):
        with self.assertRaisesRegex(MediaAssetError, "ID 형식"):
            self.store.get_asset("../secret")
        payload = mp4_bytes()
        asset = self.store.save_stream(io.BytesIO(payload), len(payload), "approved.mp4")
        with self.assertRaisesRegex(MediaAssetError, "유효기간"):
            self.store.signed_url(asset.asset_id, ttl_seconds=31 * 24 * 60 * 60)

    def test_requires_strong_signing_key_and_https_public_origin(self):
        with self.assertRaisesRegex(MediaAssetError, "32자"):
            MediaAssetStore(self.temp_dir.name, "short", "https://example.test")
        invalid = MediaAssetStore(
            self.temp_dir.name, "test-signing-key-that-is-at-least-32-chars", "http://example.test",
        )
        payload = mp4_bytes()
        asset = invalid.save_stream(io.BytesIO(payload), len(payload), "approved.mp4")
        with self.assertRaisesRegex(MediaAssetError, "HTTPS"):
            invalid.signed_url(asset.asset_id)
        invalid_path = MediaAssetStore(
            self.temp_dir.name, "test-signing-key-that-is-at-least-32-chars", "https://example.test///",
        )
        with self.assertRaisesRegex(MediaAssetError, "HTTPS"):
            invalid_path.signed_url(asset.asset_id)

    def test_public_https_origin_validation_handles_malformed_configuration(self):
        for value in (
            "http://example.test", "https://example.test/path", "https://example.test?x=1",
            "https://user:pass@example.test", "https://@example.test", "https://example.test:",
            "https://example.test:99999", "https://example.test///", "https://[::1", "https://bad host.test",
            "https://localhost", "https://api.localhost", "https://127.0.0.1",
            "https://10.0.0.8", "https://192.168.1.20", "https://[::1]",
            "https://[fc00::1]", "https://169.254.169.254",
        ):
            with self.subTest(value=value):
                self.assertFalse(is_public_https_origin(value))
        self.assertTrue(is_public_https_origin("https://example.test"))
        self.assertTrue(is_public_https_origin("https://example.test:8443/"))


if __name__ == "__main__":
    unittest.main()
