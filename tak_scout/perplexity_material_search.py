"""Search for material using one billed request per explicit action."""
from datetime import date, timedelta
from http.client import HTTPSConnection, HTTPException
import json
from urllib.parse import urlsplit


MATERIAL_QUERIES = (
    ("경제", "한국 경제 이번 주 금리 물가 한국은행 통계청 발표"),
    ("금융", "한국 증시 이번 주 반도체 주요 기업 실적 공시"),
    ("부동산", "한국 부동산 이번 주 아파트 거래량 매매가격 한국부동산원"),
    ("부동산", "한국 상가 공실 경매 낙찰률 최신 발표 보고서"),
    ("기술", "이번 주 AI 반도체 데이터센터 국내 투자 공식 발표"),
    ("경제", "이번 주 전기차 배터리 한국 기업 투자 수출 발표"),
    ("생활", "이번 주 한국 소비자 생활 정책 정부 공식 발표"),
    ("경제", "이번 주 한국 고용 소비 수출 공식 경제지표 발표"),
    ("정책", "이번 주 한국 주택 금융 정책 대출 청약 공식 발표"),
    ("과학", "이번 주 한국 에너지 전기요금 전력 산업 공식 발표"),
)


class MaterialSearchError(RuntimeError):
    """An API request failed without exposing credentials or response bodies."""


def search_once(key: str, queries: list[str]) -> list:
    if not 1 <= len(queries) <= 5:
        raise ValueError("검색어는 한 요청에 최대 5개입니다.")
    payload = {"query": queries, "country": "KR", "search_language_filter": ["ko"],
               "search_recency_filter": "week", "max_results": 20, "max_tokens_per_page": 160}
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


def article_url_key(url: str) -> tuple[str, str, str]:
    parsed = urlsplit(url)
    return ((parsed.hostname or "").removeprefix("www."), parsed.path.rstrip("/"), parsed.query)


def is_article_link(url: str) -> bool:
    host, path, _query = article_url_key(url)
    return bool(host and path and host not in {
        "news.google.com", "news.ycombinator.com", "search.naver.com", "nid.naver.com",
    } and "author" not in path.casefold().split("/"))


def find_material(key: str, today: date, safe_url, *, batch: int) -> list[dict]:
    start = (batch % 2) * 5
    rows = search_once(key, [query for _category, query in MATERIAL_QUERIES[start:start + 5]])
    candidates, seen_urls, seen_titles = [], set(), set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = safe_url(row.get("url"))
        title, snippet = row.get("title"), row.get("snippet")
        if not url or not url.startswith("https://") or not is_article_link(url):
            continue
        if not isinstance(title, str) or not isinstance(snippet, str):
            continue
        title, snippet = " ".join(title.split())[:200], " ".join(snippet.split())[:240]
        if not title or len(snippet) < 20:
            continue
        try:
            published = date.fromisoformat(row.get("date"))
        except (ValueError, TypeError):
            continue
        if not today - timedelta(days=7) <= published <= today:
            continue
        url_key = article_url_key(url)
        item = {"keyword": title, "summary": snippet, "source_urls": [url], "source_name": url_key[0],
                "published_at": published.isoformat(), "category": "Perplexity", "origin": "perplexity-search"}
        title_key = candidate_key(item)
        if not title_key or url_key in seen_urls or title_key in seen_titles:
            continue
        seen_urls.add(url_key)
        seen_titles.add(title_key)
        candidates.append(item)
        if len(candidates) == 10:
            break
    return candidates
