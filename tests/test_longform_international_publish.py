import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from content_engine import longform_international_publish as p


class ForeignPublicationTests(unittest.TestCase):
    def setUp(self):
        self.video = b"\x00\x00\x00\x18ftypisom" + b"fake-test-bytes"
        self.item = dict(language="ja", episode=2, revision=1, title="人生の知恵",
                         duration=1838, size=len(self.video), sha256=hashlib.sha256(self.video).hexdigest(),
                         voice=p.LANGS["ja"][0], chapters="00:00 はじめに", video_id=None)
        self.db = Mock()
        self.db.eligible.return_value = True
        self.db.state.return_value = None
        self.db.claim.return_value = True
        self.db.read_range.side_effect = lambda l,e,r,o,n: self.video[o:o+n]
        self.client = Mock()
        self.client.get_channel_profile.return_value = SimpleNamespace(channel_id=p.target("ja"))
        self.client.upload_short.return_value = SimpleNamespace(video_id="abcdefghijk")
        self.client.get_video_status.side_effect = [
            SimpleNamespace(found=True, processing_status="succeeded", upload_status="processed", privacy_status="private"),
            SimpleNamespace(found=True, privacy_status="public")]
        self.build = Mock(return_value=self.client)

    def test_new_authorization_targets_require_valid_video(self):
        for code in ("id", "de", "bn", "vi", "fr"):
            self.assertEqual(p.target(code), p.CHANNELS[code][1])
            self.assertIn(code, p.PUBLISH_READY_LANGUAGES)
            p.validate({**self.item, "language": code, "duration": 795, "voice": p.LANGS[code][0]})
            with self.assertRaises(ValueError):
                p.validate({**self.item, "language": code})

    def test_replacement_channels_require_verified_video_and_approved_parent(self):
        for code, cid in (("ar", "UCaDeAruzw2eTw2y6o40N8aQ"), ("th", "UCd1qWbwDSGvOVpw5YDXsJrA")):
            self.assertEqual(p.target(code), cid)
            self.assertIn(code, p.PUBLISH_READY_LANGUAGES)
            item = {**self.item, "language": code, "duration": 795, "voice": p.LANGS[code][0]}
            p.validate(item)
            p.validate({**item, "episode": 4})
            parent = dict(episode=4, revision=1, status="published", published_url=p.VIDEO_PREFIX+"abcdefghijk")
            self.assertFalse(p.approved_parent([parent], 4, 1))
            parent.update(publish_state="published", publish_channel_id=p.CHANNELS["ko"][1])
            self.assertTrue(p.approved_parent([parent], 4, 1))
            self.assertFalse(p.approved_parent([parent], 4, 2))
            with self.assertRaises(ValueError):
                p.validate({**self.item, "language": code})
        for code in ("pt", "ta"):
            with self.assertRaises(ValueError):
                p.target(code)

    def test_refresh_must_not_lose_publication_scope(self):
        client = p.YouTubeClient("id", "secret", "refresh",
            required_refresh_scopes=frozenset({p.UPLOAD_SCOPE, p.EDIT_SCOPE}),
            token_transport=lambda *args: {"access_token": "test", "scope": p.UPLOAD_SCOPE},
            channel_transport=Mock())
        with self.assertRaises(p.YouTubeAPIError):
            client.get_channel_profile()
        client.channel_transport.assert_not_called()

    def test_exact_parent_publication(self):
        record = dict(episode=2, revision=1, status="published", published_url=p.VIDEO_PREFIX+"abcdefghijk")
        self.assertTrue(p.approved_parent([record],2,1))
        self.assertFalse(p.approved_parent([record],2,2))
        self.assertFalse(p.approved_parent([{**record, "status":"approved"}],2,1))
        self.assertFalse(p.approved_parent([{**record, "published_url":"https://example.com/abcdefghijk"}],2,1))

    def test_private_then_verified_public(self):
        p._job(self.db,self.item,self.build)
        self.db.claim.assert_called_once_with(self.item)
        self.assertEqual(self.client.upload_short.call_args.kwargs["privacy_status"],"private")
        self.db.record_id.assert_called_once_with(self.item,"abcdefghijk")
        self.client.make_video_public.assert_called_once_with("abcdefghijk",p.target("ja"))
        self.db.finish.assert_called_once_with(self.item,"abcdefghijk")

    def test_parent_not_public(self):
        self.db.eligible.return_value=False
        p._job(self.db,self.item,self.build)
        self.build.assert_not_called()

    def test_wrong_channel(self):
        self.client.get_channel_profile.return_value=SimpleNamespace(channel_id=p.target("en"))
        with self.assertRaises(ValueError):
            p._job(self.db,self.item,self.build)
        self.db.claim.assert_not_called()
        self.client.upload_short.assert_not_called()

    def test_existing_claim_not_reuploaded(self):
        self.db.state.return_value=dict(status="upload_uncertain",revision=1,sha256=self.item["sha256"],channel_id=p.target("ja"))
        p._job(self.db,self.item,self.build)
        self.client.upload_short.assert_not_called()
        self.build.assert_not_called()

    def test_ambiguous_upload_is_not_retried(self):
        self.client.upload_short.side_effect=p.YouTubeAPIError("unknown")
        p._job(self.db,self.item,self.build)
        self.db.flag.assert_called_once_with(self.item,"uploading","upload_uncertain")
        self.client.make_video_public.assert_not_called()

    def test_resume_known_private_video(self):
        self.item["video_id"]="abcdefghijk"
        self.db.state.return_value=dict(status="private_processing",revision=1,sha256=self.item["sha256"],
                                        channel_id=p.target("ja"),video_id="abcdefghijk")
        p._job(self.db,self.item,self.build)
        self.client.upload_short.assert_not_called()
        self.db.finish.assert_called_once_with(self.item,"abcdefghijk")

    def test_unknown_existing_video_refuses_duplicate(self):
        self.item["video_id"]="abcdefghijk"
        p._job(self.db,self.item,self.build)
        self.build.assert_not_called()

    def test_invalid_bytes_never_claim(self):
        self.video=b"\x00"*len(self.video)
        with self.assertRaises(ValueError):
            p._job(self.db,self.item,self.build)
        self.db.claim.assert_not_called()
        self.client.upload_short.assert_not_called()

    def test_failed_processing_blocks(self):
        self.client.get_video_status.side_effect=None
        self.client.get_video_status.return_value=SimpleNamespace(found=True,upload_status="failed",processing_status="failed")
        p._job(self.db,self.item,self.build)
        self.db.flag.assert_called_once_with(self.item,"private_processing","blocked")
        self.client.make_video_public.assert_not_called()

    def test_processing_pending_never_public(self):
        self.client.get_video_status.side_effect=None
        self.client.get_video_status.return_value=SimpleNamespace(found=True,upload_status="uploaded",processing_status="processing")
        p._job(self.db,self.item,self.build)
        self.client.make_video_public.assert_not_called()
        self.db.finish.assert_not_called()

    def test_wrong_oauth_channel_never_saved(self):
        with patch.object(p,"vault") as vault:
            with self.assertRaises(p.SocialOAuthError):
                p.save_connection("ja",dict(profile=dict(account_id=p.target("en"))))
            vault.assert_not_called()

    def test_language_keys_are_distinct(self):
        self.assertEqual(len({p.job_key(l,2) for l in p.ACTIVE_LANGUAGES}),11)
        with self.assertRaises(ValueError):
            p.target("zh_TW")


if __name__ == "__main__":
    unittest.main()
