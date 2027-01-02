"""Search for material using one billed request per explicit action."""
from datetime import date, timedelta
from difflib import SequenceMatcher
from http.client import HTTPSConnection, HTTPException
import json
import re
from urllib.parse import parse_qsl, urlsplit

from tak_scout.blog_material import blog_relevance

MATERIAL_QUERIES = (
    "최근 한국 아파트 가격 실거래 청약 공급 새 발표 수치 기사",
    "최근 한국 법원 경매 낙찰가율 상가 공실 임대료 시장 데이터 보도",
    "최근 한국 주택담보대출 전세 보증 대출 요건 변경 보도자료",
    "최근 한국은행 기준금리 코픽스 주택담보대출 금리 변동 수치 뉴스 기사",
    "최근 한국 주택 취득세 양도세 종부세 공시가격 변경 시행일 보도",
    "최근 한국 부동산 경매 거래 신고 신규 지표 지역별 변화 기사",
    "최근 한국 경락잔금대출 DSR 정책모기지 신청 조건 기사",
    "최근 한국 재개발 재건축 분양 청약 일정 국토부 보도",
    "최근 한국 아파트 빌라 단독주택 실거래 가격 통계 전월 대비 기사",
    "최근 한국 전세 월세 보증금 임대차 시장 통계 기사",
)
NON_ARTICLE_HOSTS = {
    "news.google.com", "news.ycombinator.com", "search.naver.com", "nid.naver.com",
    "blog.naver.com", "namu.wiki", "wikipedia.org", "youtube.com", "youtu.be",
    "threads.com", "instagram.com", "facebook.com",
}
NON_ARTICLE_PATH = re.compile(r"(?:^|/)(?:author|authors|category|categories|tag|tags|search|login|signin|archive|archives)(?:/|$)", re.I)
INDEX_TITLE = re.compile(r"^(?:뉴스 홈|전체 기사|전체기사|최신 뉴스|최신뉴스|보도자료 목록|통계 조회|경제지표 대시보드|로그인)(?:\s*[|｜\-]|$)")
NEWS_HOSTS = {
    "yna.co.kr", "khan.co.kr", "hankyung.com", "mk.co.kr", "hani.co.kr",
    "chosun.com", "chosunbiz.com", "donga.com", "joongang.co.kr", "news.sbs.co.kr",
    "imnews.imbc.com", "news.kbs.co.kr", "newsis.com", "news1.kr",
}
OFFICIAL_HOSTS = {"bok.or.kr", "reb.or.kr", "hf.go.kr", "fss.or.kr", "kostat.go.kr", "kosis.kr", "khug.or.kr"}
DETAIL = re.compile(r"\d[\d,.]*\s*(?:%p?|퍼센트|만\s*원|억\s*원|조\s*원|원|건|가구|세대|개소|년|월|일)")
EVENT = re.compile(r"발표|시행|개정|확정|공시|접수|낙찰|변경|인상|인하|공급|배정|수주|집계")
HEADLINE_FACT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(%p?|조|억|만\s*원|건|가구|세대)")
HEADLINE_TOPIC = re.compile(r"경매|낙찰|반도체|데이터센터|수출|수입|대출|금리|전세|공급|실거래|미분양|청약|공실|임대료|물가|공시|고용|연금")


class MaterialSearchError(RuntimeError):
    """An API request failed without exposing credentials or response bodies."""


def search_once(key: str, queries: list[str]) -> list:
    if not 1 <= len(queries) <= 5:
        raise ValueError("검색어는 한 요청에 최대 5개입니다.")
    payload = {"query": queries, "country": "KR", "search_language_filter": ["ko"],
               "search_recency_filter": "week", "max_results": 20, "max_tokens_per_page": 320}
    connection = HTTPSConnection("api.perplexity.ai", timeout=8)
    try:
        connection.request("POST", "/search", json.dumps(payload), {
            "Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise MaterialSearchError(f"Perplexity 검색 요청이 실패했습니다 (HTTP {response.status}).")
        raw = response.read(128_001)
        if len(raw) > 128_000:
            raise MaterialSearchError("Perplexity 검색 응답이 너무 큽니다.")
        results = json.loads(raw).get("results")
        if not isinstance(results, list):
            raise MaterialSearchError("Perplexity 검색 응답에 결과 목록이 없습니다.")
        return results[:20]
    except (OSError, HTTPException, ValueError, AttributeError):
        raise MaterialSearchError("Perplexity 검색 연결 또는 응답을 확인하지 못했습니다.") from None
    finally:
        connection.close()


def candidate_key(item: dict) -> str:
    return "".join(char for char in item["keyword"].casefold() if char.isalnum())


def article_url_key(url: str) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    parsed = urlsplit(url)
    params = tuple(sorted(
        (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in {"fbclid", "gclid", "igshid", "ref"}
    ))
    return ((parsed.hostname or "").removeprefix("www."), parsed.path.rstrip("/"), params)


def is_article_link(url: str) -> bool:
    host, path, params = article_url_key(url)
    return bool(host and path and not _on_domain(host, NON_ARTICLE_HOSTS)
                and not NON_ARTICLE_PATH.search(path)
                and (params or path.casefold() not in {"/news", "/index.html", "/index", "/main", "/home", "/press"}))


def _on_domain(host, domains):
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def same_article(left: dict, right: dict) -> bool:
    """Compare original URLs and headlines without looking up or fetching either page."""
    left_urls = {article_url_key(url) for url in left["source_urls"]}
    if left_urls.intersection(article_url_key(url) for url in right["source_urls"]):
        return True
    a, b = candidate_key(left), candidate_key(right)
    if a and (a == b or (min(len(a), len(b)) >= 16 and SequenceMatcher(None, a, b).ratio() >= .88)):
        return True

    def story_signals(title):
        words = set(re.findall(r"[가-힣a-z]{2,}", title.casefold()))
        facts = {(number.replace(",", ""), unit.replace(" ", ""))
                 for number, unit in HEADLINE_FACT.findall(title)}
        return words, facts, set(HEADLINE_TOPIC.findall(title))

    left_words, left_facts, left_topics = story_signals(left["keyword"])
    right_words, right_facts, right_topics = story_signals(right["keyword"])
    return bool(left_facts & right_facts and left_topics & right_topics and len(left_words & right_words) >= 2)


def distinct_articles(items) -> list[dict]:
    kept = []
    for item in items:
        if not any(same_article(item, previous) for previous in kept):
            kept.append(item)
    return kept


def _article_score(host: str, path: str, title: str, snippet: str, age: int) -> int:
    source = (5 if _on_domain(host, OFFICIAL_HOSTS) or host.endswith(".go.kr") else
              3 if _on_domain(host, NEWS_HOSTS) else 0)
    article = 2 if re.search(r"article|newsview|view|release|briefing|/\d{5,}", path, re.I) else 0
    detail = min(3, len(set(DETAIL.findall(f"{title} {snippet}")))) * 2
    event = 2 if EVENT.search(title) else 0
    return max(0, 14 - 2 * age) + source + article + detail + event


def find_material(key: str, today: date, safe_url, *, batch: int, baseline=()) -> list[dict]:
    start = (batch % 2) * 5
    rows = search_once(key, list(MATERIAL_QUERIES[start:start + 5]))
    ranked = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = safe_url(row.get("url"))
        title, snippet = row.get("title"), row.get("snippet")
        if not url or not url.startswith("https://") or not is_article_link(url):
            continue
        if not isinstance(title, str) or not isinstance(snippet, str):
            continue
        title, snippet = " ".join(title.split())[:200], " ".join(snippet.split())[:360]
        if not re.search(r"[가-힣]", title) or INDEX_TITLE.search(title) or len(snippet) < 20:
            continue
        if not blog_relevance(title, snippet):
            continue
        try:
            published = date.fromisoformat(row.get("date"))
        except (ValueError, TypeError):
            continue
        if not today - timedelta(days=7) <= published <= today:
            continue
        host, path, _ = article_url_key(url)
        item = {"keyword": title, "summary": snippet, "source_urls": [url], "source_name": host,
                "published_at": published.isoformat(), "category": "Perplexity", "origin": "perplexity-search"}
        if any(same_article(item, previous) for previous in baseline):
            continue
        ranked.append((_article_score(host, path, title, snippet, (today - published).days), item))

    selected, overflow, used_hosts = [], [], {}
    for item in distinct_articles(item for _, item in sorted(ranked, key=lambda entry: -entry[0])):
        host = item["source_name"]
        count = used_hosts.get(host, 0)
        (selected if count < 2 else overflow).append(item)
        used_hosts[host] = count + 1
    return (selected + overflow)[:10]
