import io
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

from content_engine import longform_media as m
from scripts import render_longform_review as renderer


class LongformMediaTests(unittest.TestCase):
    def record(self):
        return {"episode": 1, "revision": 1, "title": "Test", "script": "## Opening\nOriginal prose", "status": "pending", "video_url": "", "duration_seconds": 0}

    def metadata(self, video):
        return {"episode": 1, "revision": 1, "script_sha256": m.script_hash(self.record()["script"]), "sha256": hashlib.sha256(video).hexdigest(), "duration_seconds": 2400, "chapters": "00:00 Test", "voice": "ko-KR-InJoonNeural", "decode_check": "pass"}

    def test_pending_and_stale(self):
        item = self.record()
        self.assertEqual(m.pending([item])["status"], "render_pending")
        meta = self.metadata(b"fake")
        updated = m.update_record([item], meta)
        self.assertEqual(updated[0]["duration_seconds"], 2400)
        self.assertEqual(updated[0]["status"], "pending")
        self.assertEqual(m.pending(updated)["status"], "no_pending")
        self.assertIsNone(m.update_record([dict(item, revision=2)], meta))
        self.assertIsNone(m.update_record([dict(item, script="Changed")], meta))
        self.assertIsNone(m.update_record([dict(item, status="approved")], meta))

    def test_upload_integrity(self):
        video = b"\0\0\0\x20ftypfake-video"
        meta = self.metadata(video)
        package = json.dumps(meta).encode() + b"\n" + video
        self.assertEqual(m.read_upload(io.BytesIO(package), len(package)), (meta, video))
        with self.assertRaises(ValueError):
            m.read_upload(io.BytesIO(package[:-1]), len(package))

    def test_ranges(self):
        self.assertEqual(m.byte_range("bytes=100-199", 1000), (100, 199, True))
        self.assertEqual(m.byte_range("bytes=-20", 1000), (980, 999, True))
        self.assertEqual(m.byte_range("", 1000), (0, 999, False))
        with self.assertRaises(ValueError): m.byte_range("bytes=1000-", 1000)

    def test_exact_workflow_authorization(self):
        claims = {"repository": "sopptak/tak-auto", "ref": m.REF, "workflow_ref": m.WORKFLOW, "event_name": "push"}
        with patch.object(m.KEYS, "get_signing_key_from_jwt", return_value=Mock()), patch.object(m.jwt,"decode",return_value=claims):
            self.assertTrue(m.authorize("Bearer test"))
            claims["workflow_ref"] = "unrelated"
            self.assertFalse(m.authorize("Bearer test"))
        self.assertFalse(m.authorize("Basic test"))

    def test_renderer_preserves_chapters_and_blocks(self):
        self.assertEqual(renderer.split_script("# Title\n\n## A\nFirst.\n\n## B\nSecond."), [("A", "First."), ("B", "Second.")])
        self.assertTrue(all(len(c) <= 1300 for c in renderer.chunks("a" * 4000)))


if __name__ == "__main__": unittest.main()
