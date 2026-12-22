from datetime import date
import unittest
from unittest.mock import patch

from tak_scout.perplexity_material_search import find_material


TODAY = date(2026, 12, 21)


def article(title, url, *, published="2026-12-21", snippet="발표 기관은 지원 대상과 세부 신청 기준을 설명했습니다."):
    return {"title": title, "url": url, "date": published, "snippet": snippet}


class PerplexityMaterialSearchTests(unittest.TestCase):
    def test_recent_originals_beat_general_ranked_results(self):
        primary = article("전세보증 지원 확대 발표", "https://www.molit.go.kr/briefing/view?id=16",
                          snippet="21일 공개한 제도 개편으로 최대 300만 원을 지원하고 2월부터 신청을 받습니다.")
        original = article("법원 경매 낙찰가율 81% 발표", "https://www.yna.co.kr/article/AKR1")
        rows = [
            article("경제지표 대시보드 | 현황", "https://index.example/dashboard"),
            article("일반 경제 전망 칼럼", "https://report.example/weekly", published="2026-12-15"),
            article("집계 범위가 불명확한 페이지", "https://ko.wikipedia.org/wiki/경매"),
            article("내일 자료", "https://report.example/future", published="2026-12-22"),
            article("옛날 관련 기사", "https://report.example/archive/a", published="2026-12-11"),
            original, primary,
        ]
        with patch("tak_scout.perplexity_material_search.search_once", return_value=rows) as search:
            selected = find_material("test-only", TODAY, lambda url: url, batch=0)
        self.assertEqual([row["keyword"] for row in selected],
                         [primary["title"], original["title"], "일반 경제 전망 칼럼"])
        self.assertEqual(selected[0]["source_name"], "molit.go.kr")
        self.assertEqual(selected[0]["published_at"], "2026-12-21")
        self.assertEqual(search.call_count, 1)
        self.assertEqual(len(search.call_args.args[1]), 5)

    def test_free_duplicates_do_not_displace_new_articles_and_publishers(self):
        title = "서울 아파트 경매 낙찰가율 두 달 연속 상승 발표"
        baseline = [{"keyword": title, "source_urls": ["https://www.yna.co.kr/article/AKR1?utm_source=rss"]}]
        duplicate_url = article("경매 지표 기사", "https://yna.co.kr/article/AKR1?utm_medium=partner")
        duplicate_headline = article(title + "…", "https://news.example/article/29")
        primary = [
            article(f"보도자료에서 밝힌 제도 변경 {name}", f"https://molit.go.kr/release?id={index}")
            for index, name in enumerate(("거래 신고", "대출 서류", "청약 일정"), 1)
        ]
        other = article("반도체 수출 새 통계", "https://example.org/news/77", published="2026-12-20")
        with patch("tak_scout.perplexity_material_search.search_once",
                   return_value=[duplicate_url, duplicate_headline, *primary, other]):
            selected = find_material("test-only", TODAY, lambda url: url, batch=1, baseline=baseline)
        self.assertEqual([row["source_urls"][0] for row in selected],
                         [primary[0]["url"], primary[1]["url"], other["url"], primary[2]["url"]])
