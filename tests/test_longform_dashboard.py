import unittest
from content_engine import longform_dashboard as dash


def row(language, status="published", episode=1, revision=1, video="abcdefghijk", size=0, title="Test"):
    return dict(language=language, status=status, episode=episode, revision=revision,
                title=title, published_url=dash.VIDEO_PREFIX+video if status=="published" else "",
                bytes=size, duration=2150 if language=="ko" else 795)


class LongformDashboardTests(unittest.TestCase):
    def test_publication_retains_link_after_release(self):
        rows=[row("ko", video="aaaaaaaaaaa"),row("ja",video="bbbbbbbbbbb"),
              row("en",video="ccccccccccc"),row("es",video="ddddddddddd"),row("hi",video="eeeeeeeeeee"),
              row("zh_TW","pending")]
        result=dash.render(rows, 0)
        self.assertIn("5/12 게시", result)
        self.assertIn("원본 정리 완료", result)
        self.assertIn("미제작 외국어 원고 등록 및 품질 검증", result)
        self.assertIn("https://www.youtube.com/watch?v=eeeeeeeeeee",result)
        self.assertNotIn("/international-video/hi/1/1",result)
        self.assertNotIn("@secondhalf-wisdom-zh",result)

    def test_new_channels_enabled(self):
        page = dash.render([], 0)
        self.assertEqual(len(dash.CHANNELS), 12)
        self.assertEqual(len(set(v[1] for v in dash.CHANNELS.values())), 12)
        for code in ("id", "de", "bn", "vi", "fr"):
            self.assertIn("/connections/oauth/youtube-longform-" + code, page)
            self.assertIn(code, dash.PRODUCTION_CHANNELS)
        for code, cid in (("ar", "UCaDeAruzw2eTw2y6o40N8aQ"), ("th", "UCd1qWbwDSGvOVpw5YDXsJrA")):
            self.assertIn("/connections/oauth/youtube-longform-" + code, page)
            self.assertEqual(dash.CHANNELS[code][1], cid)
            self.assertIn(code, dash.PRODUCTION_CHANNELS)
        for code in ("pt", "ta"):
            self.assertNotIn(code, dash.CHANNELS)
            self.assertNotIn("/connections/oauth/youtube-longform-" + code, page)
        self.assertIn("한국어 승인 대기", page)

    def test_initial_completion_gate_includes_replacement_languages(self):
        rows = [row(code, episode=ep) for code in dash.PRODUCTION_CHANNELS if code not in {"ar", "th"} for ep in range(1, 4)]
        page = dash.render(rows, 0)
        self.assertIn("10/12 게시", page)
        self.assertIn("미제작 외국어 원고 등록 및 품질 검증", page)
        self.assertNotIn("다음 회차 한국어 제작", page)
        rows.extend(row(code, episode=ep) for code in ("ar", "th") for ep in range(1, 4))
        self.assertIn("다음 회차 한국어 제작", dash.render(rows, 0))

    def test_pending_never_claims_published(self):
        result=dash.render([row("ko","pending",episode=2,size=10,title="<script>alert(1)</script>")],10)
        self.assertIn("한국어 검수 승인 대기",result)
        self.assertIn("0/12 게시",result)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;",result)
        self.assertNotIn("<script>alert(1)</script>",result)

    def test_metrics_exact_channel_public_only(self):
        cid=dash.CHANNELS["ko"][1]
        def get(resource, params, token):
            self.assertEqual(token,"test-only")
            if resource=="channels":
                return {"items":[{"id":cid,"statistics":{"subscriberCount":"15","viewCount":"123"}}]}
            return {"items":[
              {"id":"aaaaaaaaaaa","snippet":{"channelId":cid},"status":{"privacyStatus":"public"},"statistics":{"viewCount":"12","likeCount":"1","commentCount":"0"}},
              {"id":"bbbbbbbbbbb","snippet":{"channelId":cid},"status":{"privacyStatus":"public"},"statistics":{"viewCount":"999"}}]}
        metrics=dash.collect_public_metrics([row("ko",video="aaaaaaaaaaa"),row("ja",video="bbbbbbbbbbb")],lambda:"test-only",get=get)
        self.assertEqual(metrics["channels"][cid]["subscribers"],15)
        self.assertEqual(metrics["videos"]["aaaaaaaaaaa"]["views"],12)
        self.assertNotIn("bbbbbbbbbbb",metrics["videos"])
        self.assertIsNone(dash.verified_id("https://evil.example/watch?v=aaaaaaaaaaa"))

    def test_shared_storage_budget(self):
        from content_engine.longform_media import TOTAL_LIMIT
        self.assertEqual(TOTAL_LIMIT, 384 * 1024 * 1024)
        self.assertEqual(dash.LIMIT, TOTAL_LIMIT)
        self.assertIn('/ 384 MiB', dash.render([], 0))

    def test_storage_gate_label(self):
        result=dash.render([row("ko","approved",episode=2)],dash.LIMIT-100)
        self.assertIn("저장 공간 확인 후 외국어 제작",result)

    def test_approval_exact_revision(self):
        from content_engine.longform_international import approved_parent
        self.assertFalse(approved_parent([{"episode":2,"revision":1,"status":"pending"}],2,1))
        self.assertFalse(approved_parent([{"episode":2,"revision":2,"status":"approved"}],2,1))
        self.assertTrue(approved_parent([{"episode":2,"revision":2,"status":"approved"}],2,2))
        self.assertTrue(approved_parent([{"episode":1,"revision":5,"status":"published"}],1,1))


if __name__=="__main__":
    unittest.main()
