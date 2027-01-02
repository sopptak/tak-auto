import hashlib
import json
import unittest
from unittest.mock import patch
from scripts import run_trend_content_mvp as app
from scripts.check_trend_factory_deployment import validate_health


class FreeModeTests(unittest.TestCase):
    def test_cloud_approval_archive_is_read_only_and_deduplicated(self):
        archived = {"status": "approved_only", "payload": {
            "title": "노1 승인 원고", "body": "복사할 본문 <script>alert(1)</script>",
        }}
        page = str(app._page({}, [], queue_snapshot={"items": [archived], "history": []},
                             approval_archive=[archived]))
        self.assertIn("노1 승인 기록 1건", page)
        self.assertEqual(page.count('data-copy="legacy-approval-0"'), 1)
        self.assertIn("복사할 본문 &lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn('복사할 본문 <script>', page)
        self.assertNotIn('name="preview_index"', page)

    def test_dashboard_loads_approval_archive_for_normal_page(self):
        archived = {"status": "approved_only", "payload": {"title": "보관 원고", "body": "승인 당시 본문"}}
        original_read = app._read_json
        def read_document(path, default):
            return [archived] if path == app.APPROVAL_ARCHIVE_PATH else original_read(path, default)
        with patch.object(app, "_read_json", side_effect=read_document) as read_archive:
            page = str(app._page({}, [], queue_snapshot={"items": [], "history": []}))
        read_archive.assert_any_call(app.APPROVAL_ARCHIVE_PATH, [])
        self.assertIn("승인 당시 본문", page)

    def test_laptop_one_approval_record_is_copyable_without_publishing(self):
        snapshot = {"items": [{"status": "approved_only", "payload": {
            "title": "확정 원고", "body": "승인 당시 본문 <script>alert(1)</script>",
        }}], "history": []}
        with patch.dict("os.environ", {"TAK_AUTO_FREE_MODE": "true", "TAK_AUTO_PUBLISHING_ENABLED": "false"}):
            page = str(app._page({}, [], queue_snapshot=snapshot))
        self.assertIn("노1 승인 기록 1건", page)
        self.assertIn('data-copy="legacy-approval-0"', page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("승인 당시 본문 <script>", page)

    def test_laptop_one_reviewed_draft_survives_shared_import(self):
        legacy = {
            "keyword": "같은 기사", "source_urls": ["https://example.com/article"],
            "blog": {"title": "확정 원고", "body": "직접 고친 본문"},
            "manual_edited_at": "2026-11-30T09:00:00Z",
        }
        legacy["blog_finalization"] = {"key": app._blog_finalization_key(legacy)}
        imported = {
            "keyword": "같은 기사", "source_urls": ["https://example.com/article"],
            "content_model": "perplexity-free-paste",
        }
        self.assertTrue(app._same_preview_topic(legacy, imported))
        self.assertTrue(app._has_reviewed_draft(legacy))
        self.assertTrue(app._blog_is_finalized(legacy))
        self.assertFalse(app._same_preview_topic(legacy, {**imported, "source_urls": ["https://example.com/other"]}))
        self.assertFalse(app._blog_is_finalized({**legacy, "blog": {"title": "확정 원고", "body": "다른 본문"}}))

        pending = {"keyword": "미확정 기사", "source_urls": ["https://example.com/pending"],
                   "blog": {"title": "미확정 원고", "body": "초안"}}
        page = str(app._page({}, [pending, legacy], queue_snapshot={"items": [], "history": []}))
        self.assertLess(page.index("같은 기사 확정된 블로그 원고"), page.index("미확정 기사 콘텐츠 미리보기"))

    def test_prepare_import_keeps_relay_link_out_of_verified_source_field(self):
        report = {"trends": [{"origin": "tak-scout", "keyword": '기사 "제목"',
                              "source_urls": ["https://news.google.com/rss/articles/example"],
                              "published_at": "2026-11-30T00:00:00+00:00"}]}
        page = str(app._page(report, [], queue_snapshot={"items": []}))
        self.assertIn('data-import-title="기사 &quot;제목&quot;"', page)
        self.assertIn('name="candidate_title"', page)
        self.assertNotIn('data-import-source=', page)
        self.assertIn("원문 URL은 원고에 넣지 마세요", page)
        self.assertIn('name="include_shorts"', page)
        self.assertIn('name="blog_url"', page)
        self.assertIn('.preview button.blog-body-copy', page)

    def test_local_opaque_origin_requires_unambiguous_loopback_host(self):
        self.assertTrue(app._loopback_request_host("127.0.0.1:8080"))
        self.assertTrue(app._loopback_request_host("localhost:8080"))
        for host in ("example.com:8080", "attacker@localhost:8080", "localhost:8080/path", "localhost:bad", "[bad"):
            with self.subTest(host=host):
                self.assertFalse(app._loopback_request_host(host))

    def test_scout_selection_filters_before_limiting_and_ranks_relevance(self):
        from datetime import datetime, timezone
        from tak_scout.models import ScoutCandidate
        now = datetime.now(timezone.utc).isoformat()
        def item(title):
            return ScoutCandidate(title, title, "기사 내용", "https://example.com/" + title, now, "피드", "general")
        excluded = [item(title) for title in ("드라마 아파트", "성형 대출", "Pixel 가격", "영국 에너지 요금", "스포츠 경매")]
        valid = [item("한국은행 발표"), item("법원 경매 낙찰가율"), item("주택담보대출 금리")]
        selected = app._select_diverse_scout_candidates(excluded + valid, limit=2)
        self.assertCountEqual(selected, valid[1:])

    def test_scout_category_leader_prefers_publisher_link(self):
        from datetime import datetime, timezone
        from tak_scout.models import ScoutCandidate
        now = datetime.now(timezone.utc).isoformat()
        relay = ScoutCandidate("relay", "주택 금리 발표 최초 공개", "변화와 영향", "https://news.google.com/rss/articles/1", now, "Google News", "tech")
        publisher = ScoutCandidate("publisher", "주택 금리 소식", "금리 변동", "https://www.bbc.com/news/technology-1", now, "BBC Technology", "tech")
        selected = app._select_diverse_scout_candidates([relay, publisher], limit=1)
        self.assertEqual(selected, [publisher])

    def test_picker_prioritizes_perplexity_and_filters_cached_news(self):
        def row(title, origin="tak-scout"):
            return {"keyword": title, "summary": "이 기사에 대한 설명입니다.", "origin": origin,
                    "source_urls": ["https://example.com/article/" + str(len(title))]}
        rows = [row("한국은행 발표"), row("드라마 아파트"), row("강제경매 낙찰"), row("Pixel 가격")]
        report = {"trends": rows, "perplexity_material_latest": {
            "rows": [row("코픽스 발표", "perplexity-search")]}}
        with patch.dict("os.environ", {"TAK_AUTO_FREE_MODE": "true"}):
            page = str(app._page(report, [], queue_snapshot={"items": []}))
        picker = page.split('id="candidate-picker">')[1].split("</select>")[0]
        self.assertLess(picker.index("코픽스 발표"), picker.index("강제경매 낙찰"))
        self.assertLess(picker.index("강제경매 낙찰"), picker.index("한국은행 발표"))
        self.assertIn('value="2" data-search-sample="false"', picker)
        self.assertNotIn("드라마 아파트", page)
        self.assertNotIn("Pixel 가격", page)
        self.assertIn("조건에 맞는 무료 소재가 적습니다.", page)
        self.assertIn("권장 운영: 하루 1~2편 고품질 발행", page)

    def test_google_news_relay_is_marked_as_unverified_original(self):
        from types import SimpleNamespace
        item = {"summary": "피드에 나온 짧은 요약입니다.", "source_urls": ["https://news.google.com/rss/articles/example"],
                "source_name": "Google News", "published_at": "2026-11-27T00:00:00+00:00", "origin": "tak-scout"}
        preview = app._make_scout_preview(item, {}, SimpleNamespace(title="기사 제목", id="knowledge-1"))
        self.assertIn("중계 링크", preview["warning"])
        self.assertIn("짧은 검토 메모", preview["warning"])
        self.assertIn("긴 블로그 원고나 완성된 쇼츠 대본이 아닙니다", preview["warning"])
        self.assertEqual(preview["status"], "preview_only_not_approved")

    def test_free_perplexity_prompt_uses_https_scout_lead(self):
        item = {"keyword": "오늘 수집한 주제", "source_urls": ["https://example.com/news"]}
        prompt = app._free_perplexity_prompt(item)
        self.assertIn("https://example.com/news", prompt)
        self.assertIn("공식 원문을 확인할 수 없으면", prompt)
        self.assertIn("[제목]", prompt)
        self.assertIn("[본문]", prompt)
        self.assertIn("부적합 소재", prompt)
        self.assertIn("경락잔금대출 문자상담 010-4120-6391", prompt)
        self.assertIn("1,100~1,500자", prompt)
        self.assertNotIn("**", prompt)
        self.assertNotIn("##", prompt)
        self.assertIn("원문 URL은 원고에 넣지 마세요", prompt)
        self.assertNotIn("## 60초 쇼츠 대본", prompt)
        optional_shorts = app._free_perplexity_prompt(item, include_shorts=True, blog_url="https://blog.example/me")
        self.assertIn("[60초 쇼츠 대본]", optional_shorts)
        self.assertNotIn("https://blog.example/me", optional_shorts)
        self.assertIn("해시태그", optional_shorts)
        self.assertEqual(app._free_perplexity_prompt({**item, "source_urls": ["javascript:alert(1)"]}), "")

    def test_candidate_check_is_optional_and_does_not_call_api(self):
        item = {"origin": "tak-scout", "keyword": "검증할 기사", "source_urls": ["https://news.google.com/rss/articles/lead"]}
        prompt = app._candidate_check_prompt(item)
        self.assertIn("원고는 쓰지 마세요", prompt)
        self.assertIn("실제 원문 주소", prompt)
        self.assertEqual(app._candidate_check_prompt({**item, "source_urls": ["javascript:alert(1)"]}), "")
        with patch.object(app.PerplexityResearchProvider, "from_environment") as provider:
            page = str(app._page({"trends": [item]}, [], queue_snapshot={"items": []}))
        provider.assert_not_called()
        self.assertIn('class="check-candidate"', page)
        self.assertIn("이 버튼은 API 충전액을 사용하지 않습니다", page)
        self.assertNotIn("javascript:alert(1)", page)

    def test_blog_only_draft_has_direct_edit_form(self):
        preview = {
            "keyword": "블로그 전용 기사", "content_model": "perplexity-free-paste",
            "blog": {"title": "블로그 전용 기사", "body": "검토 후 수정할 블로그 본문입니다."},
            "shorts": [], "source_urls": ["https://publisher.example/story"],
        }
        with patch.dict("os.environ", {"TAK_AUTO_FREE_MODE": "true"}):
            page = str(app._page({}, [preview], queue_snapshot={"items": []}))
        self.assertIn("원고 직접 수정", page)
        self.assertIn('name="target" value="blog.body"', page)
        self.assertNotIn('name="target" value="shorts.0.body"', page)

    def test_blog_copy_actions_show_separate_title_and_body(self):
        preview = {
            "keyword": "후보 이름", "content_model": "perplexity-free-paste",
            "blog": {"title": "게시할 <제목>", "body": "게시할 본문"}, "shorts": [],
        }
        with patch.dict("os.environ", {"TAK_AUTO_FREE_MODE": "true"}):
            page = str(app._page({}, [preview], queue_snapshot={"items": []}))
        self.assertIn('data-copy="blog-title-0">제목만 복사', page)
        self.assertIn('id="blog-title-0">게시할 &lt;제목&gt;</span>', page)
        self.assertIn('data-copy="blog-0">본문만 복사(해시태그 포함)', page)
        self.assertIn('id="blog-0">게시할 본문<span data-blog-link hidden>', page)
        self.assertIn('data-blog-link-choice="blog-0"> 내 블로그 주소 포함', page)
        self.assertNotIn('checked', page.split('class="blog-link-choice"', 1)[1].split('</label>', 1)[0])
        self.assertNotIn("게시할 <제목>", page)
        self.assertIn('id="paste-answer" hidden>붙여넣기', page)
        self.assertIn('<details><summary>본문 미리보기</summary><pre id="blog-0">', page)
        self.assertLess(page.index('id="blog-paste"'), page.index('id="saved-drafts"'))
        self.assertNotIn('id="daily-news"', page)
        self.assertNotIn('href="/previews/backup"', page)
        self.assertNotIn('id="restore-preview-backup"', page)

    def test_daily_news_brief_keeps_sources_and_marks_unverified(self):
        leads = [{
            "origin": "tak-scout", "keyword": f"경매 기사 {index}",
            "summary": "공개 피드에서 수집한 요약 후보입니다.",
            "source_urls": [f"https://publisher.example/{index}"],
            "published_at": "2026-12-08T00:00:00Z",
        } for index in range(12)]
        leads += [{**leads[0]}, {"origin": "manual", "keyword": "직접 입력", "summary": "직접 입력한 요약입니다.",
                   "source_urls": ["https://publisher.example/manual"]}]
        rows = app._daily_news_summary_rows({"trends": leads})
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0]["url"], "https://publisher.example/0")
        self.assertEqual(rows[0]["published"], "2026-12-08")
        with patch.dict("os.environ", {"TAK_AUTO_FREE_MODE": "false"}):
            page = str(app._page({"trends": leads}, [], queue_snapshot={"items": []}))
        self.assertIn("뉴스 요약 검토 (0/5개)", page)
        self.assertIn("원문과 날짜를 직접 확인하고 요약을 고친 뒤 저장하세요", page)
        self.assertIn('data-copy="daily-news-copy"', page)
        self.assertIn('action="/news-brief/review"', page)
        self.assertIn('name="summary" minlength="40" maxlength="600" required rows="4" placeholder="원문을 읽고 확인한 사실을 2~3문장으로 직접 요약하세요."></textarea>', page)
        self.assertIn('name="published" required value=""', page)
        self.assertNotIn("https://publisher.example/manual", [row["url"] for row in rows])

    def test_daily_brief_requires_reviewed_direct_sources_and_five_fresh_items(self):
        from datetime import datetime, timedelta
        today = datetime.now(app.KST).date().isoformat()
        leads = [{"origin": "tak-scout", "keyword": f"경매 기사 제목 {i}",
                  "summary": "피드에서 가져온 검토 전 요약 문장입니다.",
                  "source_urls": [f"https://news.google.com/rss/articles/{i}"],
                  "published_at": today + "T08:00:00+09:00"} for i in range(6)]
        report = {"trends": leads}
        candidate_id = app._daily_news_summary_rows(report)[0]["id"]
        form = {"candidate_id": [candidate_id], "title": ["직접 확인한 뉴스 기사 제목"],
                "summary": ["기사 원문과 날짜를 대조한 뒤 직접 고쳐 쓴 충분한 길이의 뉴스 요약입니다."],
                "source_url": ["https://publisher.example/story-0"], "published": [today],
                "source_checked": ["yes"]}
        with self.assertRaisesRegex(ValueError, "5~10개"):
            app._finalize_brief({"daily_brief": {"entries": []}})
        for invalid in ({**form, "source_checked": [""]},
                        {**form, "source_url": ["https://news.google.com/story"]},
                        {**form, "published": [(datetime.now(app.KST).date() - timedelta(days=8)).isoformat()]}):
            with self.assertRaises(ValueError):
                app._brief_review_entry(report, invalid)
        entries = []
        for i, row in enumerate(app._daily_news_summary_rows(report)[:5]):
            entry = app._brief_review_entry(report, {**form, "candidate_id": [row["id"]],
                                                   "source_url": [f"https://publisher.example/story-{i}"]})
            entries.append(entry)
        report["daily_brief"] = {"entries": entries}
        finalized = app._finalize_brief(report)
        self.assertEqual(len(finalized["entries"]), 5)
        self.assertEqual(finalized["date"], today)
        self.assertNotIn("candidate_id", finalized["entries"][0])
        report["daily_brief"]["finalized"] = finalized
        page = str(app._page(report, [], queue_snapshot={"items": [], "history": []}))
        self.assertIn("확정본 복사", page)
        self.assertIn('href="/news-brief/final.json"', page)
        self.assertIn("검토한 요약: 5개", page)
        report["daily_brief"]["entries"][0]["reviewed_at"] = "2026-11-01T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "오늘 원문"):
            app._finalize_brief(report)

    def test_daily_brief_http_save_finalize_export_and_refresh(self):
        import tempfile
        import threading
        from datetime import datetime, timezone
        from http.server import ThreadingHTTPServer
        from pathlib import Path
        from urllib.parse import urlencode
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {
            "TAK_AUTO_FREE_MODE": "true", "TAK_AUTO_PUBLISHING_ENABLED": "false",
            "TAK_WEB_USERNAME": "", "TAK_WEB_PASSWORD": "", "TAK_AUTO_PUBLIC_URL": "",
            "TAK_AUTO_DATA_BACKEND": "file", "TAK_AUTO_QUEUE_BACKEND": "file",
        }), patch.object(app.PerplexityResearchProvider, "from_environment") as provider:
            root = Path(directory)
            with patch.multiple(app, DATA_DIR=root, TREND_PATH=root / "trends.json",
                                PREVIEW_PATH=root / "previews.json", QUEUE_PATH=root / "queue.json"):
                leads = [{"origin": "tak-scout", "keyword": f"테스트 경매 기사 {i}",
                          "summary": "검토 전 공개 피드에서 가져온 충분한 길이의 요약입니다.",
                          "source_urls": [f"https://news.google.com/rss/articles/{i}"],
                          "published_at": datetime.now(timezone.utc).isoformat()} for i in range(6)]
                app._write_json(app.TREND_PATH, {"trends": leads})
                server = ThreadingHTTPServer(("127.0.0.1", 0), app.create_handler())
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                def post(path, data):
                    request = Request(origin + path, data=urlencode(data).encode(), headers={"Origin": origin})
                    with urlopen(request, timeout=5) as response:
                        return response.read().decode()
                try:
                    with self.assertRaises(HTTPError) as empty:
                        post("/news-brief/finalize", {})
                    self.assertEqual(empty.exception.code, 400)
                    empty.exception.close()
                    with self.assertRaises(HTTPError) as missing:
                        urlopen(origin + "/news-brief/final.json", timeout=5)
                    self.assertEqual(missing.exception.code, 404)
                    missing.exception.close()
                    today = datetime.now(app.KST).date().isoformat()
                    for i, row in enumerate(app._daily_news_summary_rows({"trends": leads})[:5]):
                        post("/news-brief/review", {
                            "candidate_id": row["id"], "title": f"직접 확인한 뉴스 기사 {i}",
                            "summary": f"기사 {i}의 원문을 확인한 뒤 직접 작성한 40자 이상의 핵심 요약 문장입니다. 사실과 날짜를 다시 대조했습니다.",
                            "source_url": f"https://publisher.example/story-{i}",
                            "published": today, "source_checked": "yes",
                        })
                    post("/news-brief/finalize", {})
                    with urlopen(origin + "/news-brief/final.json", timeout=5) as response:
                        finalized = json.loads(response.read())
                    self.assertEqual(len(finalized["entries"]), 5)
                    self.assertEqual(finalized["date"], today)
                    with urlopen(origin + "/news-brief/shorts-plan.json", timeout=5) as response:
                        storyboard = json.loads(response.read())
                    self.assertEqual(storyboard["video_count"], 1)
                    self.assertEqual(storyboard["status"], "review_required_before_video")
                    self.assertNotIn("쇼츠 구성안 복사", str(app._page(app._read_json(app.TREND_PATH, {}), [], queue_snapshot={"items": []})))
                    post("/manual", {"keyword": "별도 직접 입력 주제", "source_url": "https://example.com/manual",
                                     "facts": "첫 번째 확인한 근거 자료입니다.\n두 번째 확인한 근거 자료입니다.\n세 번째 확인한 근거 자료입니다."})
                    self.assertEqual(app._read_json(app.TREND_PATH, {})["daily_brief"]["finalized"], finalized)
                    previous = app._read_json(app.TREND_PATH, {})
                    refreshed = app._scout_trends(json.dumps({"candidates": [{
                        "title": "새 후보", "summary": "새로 수집한 공개 피드 요약 문장입니다.",
                        "source_url": "https://example.com/new", "published_at": datetime.now(timezone.utc).isoformat(),
                    }]}), previous)
                    self.assertEqual(refreshed["daily_brief"]["finalized"], finalized)
                    post("/news-brief/remove", {"candidate_id": app._daily_news_summary_rows({"trends": leads})[0]["id"]})
                    with self.assertRaises(HTTPError) as removed:
                        urlopen(origin + "/news-brief/final.json", timeout=5)
                    self.assertEqual(removed.exception.code, 404)
                    removed.exception.close()
                    with self.assertRaises(HTTPError) as missing_plan:
                        urlopen(origin + "/news-brief/shorts-plan.json", timeout=5)
                    self.assertEqual(missing_plan.exception.code, 404)
                    missing_plan.exception.close()
                    provider.assert_not_called()
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)

    def test_combined_perplexity_answer_accepts_blog_only_and_optional_shorts(self):
        blog, shorts = app._split_pasted_draft("안내\n## 블로그 원고\n기사 본문\n## 60초 쇼츠 대본\n장면 대본")
        self.assertEqual((blog, shorts), ("기사 본문", "장면 대본"))
        self.assertEqual(app._split_pasted_draft("## 블로그 원고\n본문" , include_shorts=False), ("본문", ""))
        with self.assertRaisesRegex(ValueError, "쇼츠도 만들기로"):
            app._split_pasted_draft("## 블로그 원고\n본문", include_shorts=True)
        for invalid in ("블로그 원고\n기사만", "쇼츠 대본\n장면\n블로그 원고\n기사", "블로그 원고\n기사\n쇼츠 대본\n장면\n쇼츠 대본\n다른 장면"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                app._split_pasted_draft(invalid)

    def test_plain_text_paste_keeps_ten_tags_and_separates_shorts(self):
        tags = "#경매 #아파트 #전세 #공매 #경락 #대출 #금리 #코픽스 #DSR #주담대"
        raw = ("**[제목]** __아파트 경매__\r\n[본문]\r\n### 01. 확인\n"
               "- **낙찰가**\n\n\n\n__다음 문단__\n" + tags +
               "\n[60초 쇼츠 대본]\n- 쇼츠 대사")
        blog, shorts = app._split_pasted_draft(raw)
        title, body = app._clean_blog(blog)
        self.assertEqual(title, "아파트 경매")
        self.assertEqual(body, "01. 확인\n낙찰가\n\n\n다음 문단\n" + tags)
        self.assertEqual(shorts, "- 쇼츠 대사")
        self.assertEqual(app._append_blog_footer(body, "", title).splitlines()[-1], tags)
        self.assertEqual(app._clean_blog("제목: **주담대**\n본문"), ("주담대", "본문"))
        self.assertEqual(app._clean_blog("[제목]\n주담대\n[본문]\n내용"), ("주담대", "내용"))
        with self.assertRaisesRegex(ValueError, "부적합 소재"):
            app._split_pasted_draft("부적합 소재", include_shorts=False)

    def test_optional_blog_link_preserves_tags_and_article_urls(self):
        body = "원문 https://news.example/article\n\n내 블로그: https://blog.example/me\n\n해시태그: #뉴스"
        preview = app._blog_copy_preview(body, "blog-0")
        self.assertEqual(preview, '<pre id="blog-0">원문 https://news.example/article'
                         '<span data-blog-link hidden>\n\n내 블로그: https://blog.example/me</span>'
                         '\n\n해시태그: #뉴스</pre>')
        self.assertEqual(app._append_blog_footer("본문", "", "주제"), "본문\n\n#주제")

    def test_official_source_extraction_and_blog_footer(self):
        answer = "## 블로그 원고\n본문\n확인한 공식 원문 URL: https://publisher.example/story\n발표 날짜: 2026-11-30"
        self.assertEqual(app._official_source_url_from_answer(answer), "https://publisher.example/story")
        bold_answer = "**블로그 원고:**\r\n본문\r\n- **확인한 공식 원문 URL:** [원문](https://publisher.example/story)"
        self.assertEqual(app._official_source_url_from_answer(bold_answer), "https://publisher.example/story")
        self.assertTrue(app._split_pasted_draft(bold_answer, include_shorts=False)[0].startswith("본문"))
        self.assertIsNone(app._official_source_url_from_answer("공식 원문 URL: https://news.google.com/story"))
        blog = app._append_blog_footer("본문", "https://blog.example/me", "새 기술 발표 소식")
        self.assertIn("내 블로그: https://blog.example/me", blog)
        self.assertNotIn("해시태그:", blog)
        self.assertGreaterEqual(blog.count("#"), 3)
        self.assertLess(blog.rfind("내 블로그:"), blog.rfind("#기술"))
        self.assertTrue(blog.endswith("#기술 #발표 #소식"))
        cleaned = app._append_blog_footer("본문\n**블로그 링크:** https://wrong.example\n**해시태그:** #새소식 #새소식", "https://blog.example/me", "주제")
        self.assertEqual(cleaned, "본문\n\n내 블로그: https://blog.example/me\n\n#새소식")

    def test_free_mode_blocks_paid_provider_even_with_key(self):
        with patch.dict("os.environ", {"TAK_AUTO_FREE_MODE": "true", "TAK_SCOUT_PERPLEXITY_API_KEY": "unused"}), patch.object(app.PerplexityResearchProvider, "from_environment") as provider:
            with self.assertRaises(ValueError):
                app._paid_research_provider()
            provider.assert_not_called()

    def test_refresh_keeps_recent_articles_and_preserves_previous_on_stale_feeds(self):
        from datetime import datetime, timedelta, timezone
        from tak_scout.models import ScoutCandidate
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        def candidate(name, age):
            return ScoutCandidate(name, name, "충분한 길이의 경매 출처 요약입니다.", f"https://example.com/{name}",
                                  (now - age).isoformat(), "검증 피드", "general")
        previous = {"trends": [{"keyword": "기존 후보", "origin": "manual"}]}
        with patch.object(app, "blog_feeds", return_value=[{"url": "https://example.com/rss"}]), \
                patch.object(app, "collect_all", return_value=([candidate("today", timedelta(days=1)),
                    candidate("old", timedelta(days=8))], [])):
            report = app._refresh_scout_trends(previous, now=now)
        self.assertEqual([row["keyword"] for row in report["trends"]], ["today", "기존 후보"])
        with patch.object(app, "blog_feeds", return_value=[]), \
                patch.object(app, "collect_all", return_value=([candidate("old", timedelta(days=8))], [])):
            with self.assertRaisesRegex(ValueError, "최근 7일"):
                app._refresh_scout_trends(previous, now=now)
        self.assertEqual(previous["trends"][0]["keyword"], "기존 후보")

    def test_refresh_selects_usable_article_before_ranking(self):
        from datetime import datetime, timezone
        from tak_scout.models import ScoutCandidate
        now = datetime.now(timezone.utc)
        empty = ScoutCandidate("empty", "충격 발표", "", "https://example.com/empty", now.isoformat(), "빈 피드", "tech")
        usable = ScoutCandidate("usable", "기술 기사", "원문을 설명하는 충분한 길이의 경매 요약입니다.", "https://example.com/usable", now.isoformat(), "기술 피드", "tech")
        with patch.object(app, "blog_feeds", return_value=[]), patch.object(app, "collect_all", return_value=([empty, usable], [])):
            report = app._refresh_scout_trends({}, now=now)
        self.assertEqual([row["keyword"] for row in report["trends"]], ["기술 기사"])

    def test_imported_scout_age_warning_uses_publication_time(self):
        from datetime import datetime, timedelta, timezone

        now = datetime(2026, 11, 27, tzinfo=timezone.utc)
        item = {"origin": "tak-scout", "published_at": (now - timedelta(days=8)).isoformat()}
        self.assertIn("7일", app._scout_age_warning(item, now=now))
        item["published_at"] = (now - timedelta(days=1)).isoformat()
        self.assertEqual(app._scout_age_warning(item, now=now), "")
        item["published_at"] = ""
        self.assertIn("확인할 수 없습니다", app._scout_age_warning(item, now=now))

    def test_manual_input_to_template_and_queue_payload(self):
        item = app._manual_trend({"keyword": ["생활 정보"], "source_url": ["https://example.com/source"], "facts": ["첫 번째 확인한 근거 자료입니다.\n두 번째 확인한 근거 자료입니다.\n세 번째 확인한 근거 자료입니다."]})
        with patch.object(app.PerplexityResearchProvider, "from_environment") as provider:
            preview = app._make_preview(item, {"citations": item["source_urls"]})
            provider.assert_not_called()
        self.assertEqual(preview["status"], "preview_only_not_approved")
        self.assertTrue(app._queue_payload_for_platform(preview, "threads"))

    def test_manual_input_rejects_unsafe_source_and_insufficient_evidence(self):
        for source, facts in [("javascript:alert(1)", "a"), ("https://example.com", "a")]:
            with self.assertRaises(ValueError):
                app._manual_trend({"keyword": ["topic"], "source_url": [source], "facts": [facts]})

    def test_free_readiness_needs_storage_and_auth_but_no_paid_key(self):
        env = {"TAK_AUTO_FREE_MODE": "true", "TAK_WEB_USERNAME": "operator", "TAK_WEB_PASSWORD": "password"}
        with patch.object(app, "USING_EPHEMERAL_STORAGE", False):
            health = app._health_payload(env)
        self.assertTrue(health["ready"])
        self.assertFalse(health["perplexity_configured"])
        self.assertEqual(validate_health(health), [])
        with patch.object(app, "USING_EPHEMERAL_STORAGE", True):
            self.assertFalse(app._health_payload(env)["ready"])

    def test_many_scout_drafts_keep_edited_copy_and_same_title_sources(self):
        import tempfile
        import threading
        from datetime import datetime, timezone
        from http.server import ThreadingHTTPServer
        from pathlib import Path
        from urllib.parse import urlencode
        from urllib.request import Request, urlopen

        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {
            "TAK_AUTO_FREE_MODE": "true", "TAK_AUTO_PUBLISHING_ENABLED": "false",
            "TAK_WEB_USERNAME": "", "TAK_WEB_PASSWORD": "", "TAK_AUTO_PUBLIC_URL": "",
        }), patch.object(app.PerplexityResearchProvider, "from_environment") as provider:
            root = Path(directory)
            with patch.multiple(app, DATA_DIR=root, TREND_PATH=root / "trends.json", PREVIEW_PATH=root / "previews.json", QUEUE_PATH=root / "queue.json"):
                server = ThreadingHTTPServer(("127.0.0.1", 0), app.create_handler())
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                def post(path, data):
                    request = Request(origin + path, data=urlencode(data).encode(), headers={"Origin": origin})
                    with urlopen(request, timeout=5) as response:
                        return response.read()
                try:
                    candidates = [{
                        "title": "공통 제목" if index < 2 else f"주제 {index}",
                        "summary": f"출처 {index}에서 확인한 충분한 길이의 경매 원본 요약입니다.",
                        "source_url": f"https://example.com/article/{index}",
                        "source_name": "검증 피드",
                        "published_at": datetime.now(timezone.utc).isoformat(),
                    } for index in range(11)]
                    app._write_json(app.TREND_PATH, app._scout_trends(json.dumps({"candidates": candidates}), {}))
                    post("/generate", {"index": "0"})
                    original = app._read_json(app.PREVIEW_PATH, [])[0]["blog"]["body"]
                    edited = "원문 확인 뒤 수정한 원고"
                    post("/scout/edit", {"preview_index": "0", "target": "blog.body",
                         "base_hash": hashlib.sha256(original.encode()).hexdigest(), "body": edited})
                    for index in range(1, len(candidates)):
                        post("/generate", {"index": str(index)})
                    previews = app._read_json(app.PREVIEW_PATH, [])
                    self.assertEqual(len(previews), 11)
                    self.assertEqual(previews[-1]["blog"]["body"], edited)
                    self.assertEqual(len([row for row in previews if row["keyword"] == "공통 제목"]), 2)
                    self.assertEqual(len({row["source_urls"][0] for row in previews}), 11)
                    provider.assert_not_called()
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)

    def test_free_http_flow_and_paid_route_guards(self):
        import tempfile
        import threading
        from pathlib import Path
        from datetime import datetime, timedelta, timezone
        from http.server import ThreadingHTTPServer
        from urllib.parse import urlencode
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        from content_engine.publishing_queue import PublishingQueue
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {
            "TAK_AUTO_FREE_MODE": "true", "TAK_AUTO_PUBLISHING_ENABLED": "false",
            "TAK_WEB_USERNAME": "", "TAK_WEB_PASSWORD": "", "TAK_AUTO_PUBLIC_URL": "",
        }), patch.object(app.PerplexityResearchProvider, "from_environment") as provider:
            root = Path(directory)
            with patch.multiple(app, DATA_DIR=root, TREND_PATH=root / "trends.json", PREVIEW_PATH=root / "previews.json", QUEUE_PATH=root / "queue.json"):
                (root / "tak_auto_preferences.json").write_text(json.dumps({"blog_url": "https://blog.example/initial"}), encoding="utf-8")
                server = ThreadingHTTPServer(("127.0.0.1", 0), app.create_handler())
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                def post(path, data):
                    request = Request(origin + path, data=urlencode(data).encode(), headers={"Origin": origin})
                    with urlopen(request, timeout=5) as response:
                        return response.read().decode()
                try:
                    post("/manual", {"keyword": "생활 정보", "source_url": "https://example.com/source", "facts": "첫 번째 확인한 근거 자료입니다.\n두 번째 확인한 근거 자료입니다.\n세 번째 확인한 근거 자료입니다."})
                    post("/generate", {"index": "0"})
                    preview = app._read_json(app.PREVIEW_PATH, [])[0]
                    self.assertEqual(PublishingQueue(app.QUEUE_PATH).snapshot()["items"], [])
                    post("/queue/approve", {"preview_index": "0", "draft_fingerprint": app._draft_fingerprint(preview),
                                               "platform": "threads", "scheduled_at": (datetime.now(app.KST) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")})
                    self.assertEqual(len(PublishingQueue(app.QUEUE_PATH).snapshot()["items"]), len(preview["threads"]))
                    with self.assertRaises(HTTPError) as error:
                        post("/discover", {})
                    self.assertEqual(error.exception.code, 400)
                    error.exception.close()
                    from tak_scout.models import ScoutCandidate
                    fresh = ScoutCandidate("scout-fresh", "오늘 수집한 주제", "오늘 확인할 수 있는 경매 원본 요약입니다.", "https://example.com/fresh", datetime.now(timezone.utc).isoformat(), "검증 피드", "general")
                    with patch.object(app, "collect_all", return_value=([fresh], [])):
                        post("/scout/refresh", {})
                        with patch.dict("os.environ", {"TAK_SCOUT_PERPLEXITY_API_KEY": "test-only"}), \
                                patch("tak_scout.perplexity_material_search.search_once", return_value=[{
                                    "title": "유료 검색 결과 제목", "snippet": "유료 검색 결과에 나온 대출 기사 요약입니다.",
                                    "url": "https://publisher.example/paid", "date": datetime.now(app.KST).date().isoformat(),
                                }, {
                                    "title": "로그인 경유 결과", "snippet": "본문으로 바로 연결되지 않는 링크 결과입니다.",
                                    "url": "https://nid.naver.com/nidlogin.logout", "date": datetime.now(app.KST).date().isoformat(),
                                }]) as search:
                            paid_page = post("/scout/perplexity", {})
                            self.assertIn("Perplexity 소재 1개를 찾았습니다", paid_page)
                            self.assertIn("Perplexity로 소재 더 찾기", paid_page)
                            self.assertIn("Perplexity · 유료 검색 결과 제목", paid_page)
                            self.assertIn("무료 · 오늘 수집한 주제", paid_page)
                            self.assertIn("publisher.example · " + datetime.now(app.KST).date().isoformat(), paid_page)
                            self.assertIn("무료 목록과 주소·제목이 겹치지 않는 후보 1개", paid_page)
                            self.assertNotIn("로그인 경유 결과", paid_page)
                            with urlopen(origin, timeout=5):
                                self.assertEqual(search.call_count, 1)
                            post("/scout/perplexity", {})
                            self.assertEqual(search.call_count, 2)
                            self.assertTrue(all(len(call.args[1]) == 5 for call in search.call_args_list))
                            self.assertNotEqual(search.call_args_list[0].args[1], search.call_args_list[1].args[1])
                            latest = app._read_json(app.TREND_PATH, {})["perplexity_material_latest"]
                            self.assertEqual(len(latest["rows"]), 1)
                    self.assertIn("오늘 수집한 주제", app._read_json(app.TREND_PATH, {})["trends"][0]["keyword"])
                    self.assertEqual(app._read_json(app.TREND_PATH, {})["trends"][0]["category"], "종합")
                    scout_pack = {"generated_at": "2026-11-26T00:00:00Z", "candidates": [
                        {"title": "탁스카우트 검증 주제", "summary": "수집 피드에 포함된 경매 원본 요약입니다.",
                         "source_url": "https://example.com/scout", "source_name": "검증 피드", "category": "tech",
                         "published_at": datetime.now(timezone.utc).isoformat()},
                        {"title": "지난 주 소식", "summary": "날짜 확인을 요구할 충분한 길이의 경매 원본 요약입니다.",
                         "source_url": "https://example.com/old", "source_name": "검증 피드",
                         "published_at": (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()},
                        {"title": "잘못된 주소", "summary": "선택지에 나타나지 않아야 하는 후보입니다.",
                         "source_url": "javascript:alert(1)"},
                    ]}
                    scout_path = root / "tak_scout_daily.json"
                    scout_path.write_text(json.dumps(scout_pack), encoding="utf-8")
                    with patch.dict("os.environ", {"TAK_SCOUT_DAILY_PACK": str(scout_path)}):
                        html = post("/scout/import", {})
                    self.assertEqual(app._read_json(app.TREND_PATH, {})["trends"][0]["category"], "기술")
                    self.assertRegex(html, r'<body class="free-mode(?: [^"]+)?">')
                    self.assertIn('.free-mode .stage-two{display:none}', html)
                    self.assertIn('href="#free-import"', html)
                    self.assertIn('id="saved-drafts"', html)
                    self.assertIn("탁스카우트 검증 주제", html)
                    self.assertIn("요청문 보기 · 직접 복사", html)
                    self.assertIn('>요청문만 복사</button>', html)
                    self.assertIn('class="open-perplexity">복사하고 Perplexity 열기</button>', html)
                    self.assertIn('id="candidate-picker"', html)
                    for step in ("source", "paste", "copy"):
                        self.assertIn(f'data-blog-step="{step}"', html)
                    self.assertIn("원고를 따로 붙여넣기 (선택)", html)
                    self.assertIn("입력한 내용은 그대로 유지했습니다", html)
                    self.assertNotIn('data-import-source=', html)
                    paste_form = html.split('id="perplexity-draft-form">', 1)[1].split('</form>', 1)[0]
                    self.assertNotIn('name="title"', paste_form)
                    self.assertNotIn('name="source_url"', paste_form)
                    self.assertIn('name="combined_body"', paste_form)
                    self.assertIn("공식 원문을 확인할 수 없으면", html)
                    self.assertNotIn("잘못된 주소", html)
                    upload = Request(origin + "/scout/import", data=json.dumps(scout_pack).encode(), headers={
                        "Origin": origin, "Content-Type": "application/json",
                    })
                    with urlopen(upload, timeout=5) as reply:
                        self.assertEqual(json.load(reply), {"ok": True})
                    html = post("/generate", {"index": "0"})
                    self.assertIn("본문만 복사(해시태그 포함)", html)
                    self.assertIn("쇼츠 대본 복사", html)
                    scout_draft = app._read_json(app.PREVIEW_PATH, [])[0]
                    self.assertEqual(scout_draft["source_urls"], ["https://example.com/scout"])
                    self.assertIn("원본 요약", scout_draft["blog"]["body"])
                    self.assertIn("원본 요약", scout_draft["shorts"][0]["body"])
                    self.assertEqual(scout_draft["status"], "preview_only_not_approved")
                    original = scout_draft["blog"]["body"]
                    edit = {"preview_index": "0", "target": "blog.body",
                            "base_hash": hashlib.sha256(original.encode()).hexdigest(),
                            "body": "원문 확인 후 직접 고친 블로그 원고"}
                    post("/scout/edit", edit)
                    updated = app._read_json(app.PREVIEW_PATH, [])[0]
                    self.assertEqual(updated["blog"]["body"], edit["body"])
                    self.assertEqual(updated["editorial_history"][0]["before"], original)
                    with self.assertRaises(HTTPError) as regenerate:
                        post("/generate", {"index": "0"})
                    self.assertEqual(regenerate.exception.code, 400)
                    regenerate.exception.close()
                    self.assertEqual(app._read_json(app.PREVIEW_PATH, [])[0]["blog"]["body"], edit["body"])
                    with self.assertRaises(HTTPError) as stale:
                        post("/scout/edit", edit)
                    self.assertEqual(stale.exception.code, 400)
                    stale.exception.close()
                    post("/editorial/revert", {"preview_index": "0", "revision_id": updated["editorial_history"][0]["revision_id"]})
                    self.assertEqual(app._read_json(app.PREVIEW_PATH, [])[0]["blog"]["body"], original)
                    with self.assertRaises(HTTPError) as stale_source:
                        post("/generate", {"index": "1"})
                    self.assertEqual(stale_source.exception.code, 400)
                    stale_source.exception.close()
                    post("/generate", {"index": "1", "confirm_source_age": "yes"})
                    self.assertIn("7일", app._read_json(app.PREVIEW_PATH, [])[0]["warning"])
                    self.assertEqual(len(PublishingQueue(app.QUEUE_PATH).snapshot()["items"]), len(preview["threads"]))
                    provider.assert_not_called()
                    self.assertFalse(app._health_payload()["publishing_enabled"])
                    pasted_blog = "# 실제 원문을 대조한 블로그 원고\n\n" + ("공식 자료에서 확인한 내용을 정리합니다. " * 20)
                    before = app._read_json(app.PREVIEW_PATH, [])
                    tags = "#경매 #아파트 #전세 #공매 #경락 #대출 #금리 #코픽스"
                    answer = "[제목] **법원경매**\n[본문]\n### 01. 확인\n- 낙찰가 https://example.com/a\n" + tags
                    result = json.loads(post("/perplexity/import", {"combined_body": answer, "copy_preview": "yes"}))
                    self.assertEqual(result, {"title": "법원경매", "body": "01. 확인\n낙찰가\n\n" + tags})
                    self.assertEqual(app._read_json(app.PREVIEW_PATH, []), before)
                    pasted_shorts = "0~10초 | 화면: 공식 발표문 | 자막: 오늘의 발표 | 내레이션: 공식 발표 내용을 확인합니다."
                    html = post("/perplexity/import", {"title": "무료 Perplexity 원고", "source_url": "https://example.com/official",
                                                     "blog_body": pasted_blog, "shorts_body": pasted_shorts})
                    pasted = app._read_json(app.PREVIEW_PATH, [])[0]
                    self.assertTrue(pasted["blog"]["body"].startswith("공식 자료에서 확인한 내용을 정리합니다."))
                    self.assertIn("#", pasted["blog"]["body"])
                    self.assertEqual(pasted["shorts"][0]["body"], pasted_shorts)
                    self.assertEqual(pasted["content_model"], "perplexity-free-paste")
                    self.assertEqual(pasted["status"], "preview_only_not_approved")
                    self.assertIn("본문만 복사(해시태그 포함)", html)
                    self.assertIn('name="_tak_csrf"', html)
                    opaque_form = {"title": "무료 Perplexity 원고", "source_url": "https://example.com/official",
                                   "blog_body": pasted_blog, "shorts_body": pasted_shorts,
                                   "_tak_csrf": app._LOCAL_CSRF_TOKEN}
                    opaque_request = Request(origin + "/perplexity/import", data=urlencode(opaque_form).encode(),
                                             headers={"Origin": "null", "Content-Type": "application/x-www-form-urlencoded"})
                    with urlopen(opaque_request, timeout=5) as opaque_response:
                        self.assertEqual(opaque_response.status, 200)
                    cloud_headers = {
                        "Origin": "null", "Content-Type": "application/x-www-form-urlencoded",
                        "Host": "internal.render.local", "X-Forwarded-Proto": "http",
                    }
                    with patch.dict("os.environ", {"TAK_AUTO_PUBLIC_URL": "https://tak-auto.example.test"}), \
                            patch.object(app.ipaddress, "ip_address", side_effect=ValueError):
                        cloud_request = Request(origin + "/perplexity/import", data=urlencode(opaque_form).encode(),
                                                headers=cloud_headers)
                        with urlopen(cloud_request, timeout=5) as cloud_response:
                            self.assertEqual(cloud_response.status, 200)
                            self.assertEqual(cloud_response.headers["Referrer-Policy"], "same-origin")
                        missing_origin_headers = {key: value for key, value in cloud_headers.items() if key != "Origin"}
                        missing_origin_request = Request(
                            origin + "/perplexity/import", data=urlencode(opaque_form).encode(),
                            headers=missing_origin_headers,
                        )
                        with urlopen(missing_origin_request, timeout=5) as missing_origin_response:
                            self.assertEqual(missing_origin_response.status, 200)
                        bad_cloud_form = {**opaque_form, "_tak_csrf": "wrong-token"}
                        bad_cloud_request = Request(origin + "/perplexity/import", data=urlencode(bad_cloud_form).encode(),
                                                    headers=cloud_headers)
                        with self.assertRaises(HTTPError) as bad_cloud:
                            urlopen(bad_cloud_request, timeout=5)
                        self.assertEqual(bad_cloud.exception.code, 403)
                        recovery_page = bad_cloud.exception.read().decode()
                        self.assertIn("원고 저장을 한 번 더", recovery_page)
                        self.assertIn(pasted_blog.strip(), recovery_page)
                        bad_cloud.exception.close()
                        evil_origin_request = Request(
                            origin + "/perplexity/import", data=urlencode(opaque_form).encode(),
                            headers={**cloud_headers, "Origin": "https://evil.example"},
                        )
                        with self.assertRaises(HTTPError) as evil_origin:
                            urlopen(evil_origin_request, timeout=5)
                        self.assertEqual(evil_origin.exception.code, 403)
                        evil_origin.exception.close()
                    for bad_origin, bad_token in (("null", "wrong-token"), ("https://evil.example", app._LOCAL_CSRF_TOKEN)):
                        with self.subTest(origin=bad_origin):
                            denied_form = {**opaque_form, "_tak_csrf": bad_token}
                            denied_request = Request(origin + "/perplexity/import", data=urlencode(denied_form).encode(),
                                                     headers={"Origin": bad_origin, "Content-Type": "application/x-www-form-urlencoded"})
                            with self.assertRaises(HTTPError) as denied:
                                urlopen(denied_request, timeout=5)
                            self.assertEqual(denied.exception.code, 403)
                            denied.exception.close()
                    post("/perplexity/import", {"title": "잘못된 출처", "source_url": "http://example.com",
                                                "blog_body": pasted_blog, "shorts_body": pasted_shorts})
                    self.assertEqual(app._read_json(app.PREVIEW_PATH, [])[0]["source_urls"], [])
                    combined = "사실 확인 안내\n## 블로그 원고\n" + pasted_blog + "\n## 60초 쇼츠 대본\n" + pasted_shorts
                    post("/perplexity/import", {"title": "무료 Perplexity 원고", "source_url": "https://example.com/official", "include_shorts": "yes",
                                                "combined_body": combined})
                    combined_draft = app._read_json(app.PREVIEW_PATH, [])[0]
                    self.assertTrue(combined_draft["blog"]["body"].startswith("공식 자료에서 확인한 내용을 정리합니다."))
                    self.assertIn("#", combined_draft["blog"]["body"])
                    self.assertEqual(combined_draft["shorts"][0]["body"], pasted_shorts)
                    with self.assertRaises(HTTPError) as mixed_input:
                        post("/perplexity/import", {"title": "무료 Perplexity 원고", "source_url": "https://example.com/official", "include_shorts": "yes",
                                                    "combined_body": combined, "blog_body": pasted_blog})
                    self.assertEqual(mixed_input.exception.code, 400)
                    mixed_input.exception.close()
                    with self.assertRaises(HTTPError) as malformed_answer:
                        post("/perplexity/import", {"title": "원고 <script>alert(1)</script>",
                                                    "source_url": "https://example.com/official",
                                                    "combined_body": "블로그 원고\n초안 <script>alert(2)</script>"})
                    self.assertEqual(malformed_answer.exception.code, 400)
                    retry_page = malformed_answer.exception.read().decode("utf-8")
                    malformed_answer.exception.close()
                    self.assertNotIn('value="원고 &lt;script&gt;alert(1)&lt;/script&gt;"', retry_page)
                    self.assertIn("초안 &lt;script&gt;alert(2)&lt;/script&gt;", retry_page)
                    self.assertNotIn("초안 <script>", retry_page)
                    post("/scout/edit", {"preview_index": "0", "target": "blog.body",
                                         "base_hash": hashlib.sha256(combined_draft["blog"]["body"].encode()).hexdigest(),
                                         "body": "원문 확인 후 수정한 블로그 원고"})
                    self.assertEqual(app._read_json(app.PREVIEW_PATH, [])[0]["blog"]["body"], "원문 확인 후 수정한 블로그 원고")
                    modified_snapshot = app._read_json(app.PREVIEW_PATH, [])[0]
                    with self.assertRaises(HTTPError) as overwrite_guard:
                        post("/perplexity/import", {"title": "무료 Perplexity 원고", "source_url": "https://example.com/official",
                                                    "blog_body": pasted_blog, "shorts_body": pasted_shorts})
                    self.assertEqual(overwrite_guard.exception.code, 400)
                    overwrite_page = overwrite_guard.exception.read().decode("utf-8")
                    overwrite_guard.exception.close()
                    self.assertIn("새 답변으로 덮어쓰지 않았습니다", overwrite_page)
                    after_guard = app._read_json(app.PREVIEW_PATH, [])[0]
                    self.assertEqual(after_guard["blog"]["body"], modified_snapshot["blog"]["body"])
                    self.assertEqual(after_guard["editorial_history"], modified_snapshot["editorial_history"])
                    blog_only_answer = (
                        "## 블로그 원고\n" + pasted_blog
                        + "\n확인한 공식 원문 URL: https://publisher.example/new-story\n발표 날짜: 2026-11-30"
                    )
                    blog_only_request = Request(origin + "/perplexity/import", data=urlencode({
                        "combined_body": blog_only_answer, "blog_url": "https://blog.example/my-page",
                        "candidate_title": "원래 뉴스 후보 제목",
                    }).encode(), headers={"Origin": origin})
                    with urlopen(blog_only_request, timeout=5) as response:
                        copy_page = response.read().decode()
                        copy_url = response.geturl()
                    blog_only = app._read_json(app.PREVIEW_PATH, [])[0]
                    draft_anchor = "draft-" + app._draft_fingerprint(blog_only)
                    self.assertTrue(copy_url.endswith("#" + draft_anchor))
                    self.assertIn(f'id="{draft_anchor}"', copy_page)
                    self.assertEqual(blog_only["keyword"], "실제 원문을 대조한 블로그 원고")
                    self.assertEqual(blog_only["source_urls"], ["https://publisher.example/new-story"])
                    self.assertNotIn("https://publisher.example/new-story", blog_only["blog"]["body"])
                    self.assertEqual(blog_only["shorts"], [])
                    self.assertIn("내 블로그: https://blog.example/my-page", blog_only["blog"]["body"])
                    self.assertIn("#", blog_only["blog"]["body"])
                    source_free = "## 블로그 원고\n" + pasted_blog
                    for answer in (
                        source_free,
                        source_free + "\n다른 시각에서 내용을 정리합니다.\n확인한 공식 원문 URL:\n"
                        "[https://example.com/other]\n(https://example.com/other)",
                        source_free,
                    ):
                        post("/perplexity/import", {"combined_body": answer})
                    without_sources = [row for row in app._read_json(app.PREVIEW_PATH, []) if not row.get("source_urls")]
                    self.assertEqual(len(without_sources), 3)
                    self.assertEqual(len({row["knowledge_id"] for row in without_sources}), 3)
                    self.assertTrue(all("https://example.com/other" not in row["blog"]["body"] for row in without_sources))
                    self.assertTrue(all(row["status"] == "preview_only_not_approved" for row in without_sources))
                    (root / "tak_auto_preferences.json").unlink()
                    saved_settings_page = app._page({}, app._read_json(app.PREVIEW_PATH, []), queue_snapshot={"items": []})
                    self.assertIn('value="https://blog.example/my-page"', saved_settings_page)
                    provider.assert_not_called()
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=2)
