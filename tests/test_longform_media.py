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

    def test_new_episode_requires_prior_publication_and_verified_cover(self):
        import base64
        from PIL import Image
        item = dict(self.record(), episode=4, cover_lines=["은퇴 후", "점심 한 끼가", "왜 서운할까?"])
        self.assertEqual(m.pending([item])["status"], "no_pending")
        parents = [dict(self.record(), episode=n, status="published") for n in range(1, 4)]
        self.assertEqual(m.pending([item, *parents])["cover_lines"], item["cover_lines"])
        video = b"\0\0\0\x20ftypfake-video"
        meta = dict(self.metadata(video), episode=4)
        def read():
            package = json.dumps(meta).encode() + b"\n" + video
            return m.read_upload(io.BytesIO(package), len(package))
        with self.assertRaises(ValueError):
            read()
        cover = io.BytesIO()
        Image.new("RGB", (1280, 720)).save(cover, "JPEG")
        meta["cover_b64"] = base64.b64encode(cover.getvalue()).decode()
        self.assertEqual(read(), (meta, video))
        meta["duration_seconds"] = 780
        with self.assertRaises(ValueError):
            read()
        meta["episode"] = 5
        self.assertEqual(read(), (meta, video))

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

    def test_large_caption_pages_keep_narration_and_timing(self):
        import re
        from scripts import longform_layout_r5 as layout
        text = "여보, 점심은 뭐 먹을까? " + "오늘은 내가 먼저 정하고 준비하고 설거지까지 할게요. " * 5
        boundaries = [{"text": word.group(), "offset": word.start() * 1800000}
                      for word in re.finditer(r"\S+", text)]
        font = Mock()
        font.getlength.side_effect = lambda s: len(s) * layout.CAPTION_SIZE
        with patch.object(layout, "caption_font", return_value=font):
            cues = layout.caption_rows(text, boundaries, len(text) * .18)
        self.assertGreater(len(cues), 1)
        self.assertTrue(all(b > a and p.count(r"\N") < 3 for a, b, p in cues))
        self.assertTrue(all(a[1] == b[0] for a, b in zip(cues, cues[1:])))
        visible = "".join(re.sub(r"\{[^}]*\}", "", p).replace(r"\N", " ") for _, _, p in cues)
        self.assertEqual("".join(visible.split()), "".join(text.split()))

    def test_renderer_preserves_chapters_and_blocks(self):
        self.assertEqual(renderer.split_script("# Title\n\n## A\nFirst.\n\n## B\nSecond."), [("A", "First."), ("B", "Second.")])
        self.assertTrue(all(len(c) <= 1300 for c in renderer.chunks("a" * 4000)))


if __name__ == "__main__": unittest.main()
