"""Topic rules for the auction and mortgage blog's material picker."""
import re
from urllib.parse import urlencode

_CORE = (
    "부동산 경매 공매 임의경매 강제경매 낙찰 유찰 경락 주담대 주택담보대출 대출 "
    "금리 코픽스 기준금리 DSR 전세 월세 아파트 빌라 단독주택 분양 청약 재개발 재건축 "
    "양도세 취득세 종부세 공시가격 실거래 주택 연체 정책모기지 보증금 국토부 한국은행 대법원 "
    "양도소득세 종합부동산세 국토교통부 COFIX"
).split()
_EXCLUDED = (
    "드라마 예능 성형 결별 열애 컴백 개봉 스포츠 홍역 백신 연예 아이돌 가십 "
    "영화배우 방송인 방송가 방송출연 야구 축구 농구 배구 골프 픽셀 PIXEL 스마트폰 아이폰 갤럭시 "
    "영국에너지요금"
).split()
_AUCTION = ("경매", "공매", "낙찰", "유찰", "경락")
_STRONG = ("주담대", "주택담보대출", "부동산", "대출")
_SPACE = re.compile(r"\s+")


def blog_feeds() -> list[dict]:
    """Keep the blog refresh focused while leaving the general Scout feeds intact."""
    sources = []
    for topic in ("법원경매 OR 공매 OR 낙찰", "주택담보대출 OR 경락잔금대출 OR 코픽스 OR DSR",
                  "부동산 OR 아파트 OR 전세 OR 재건축 OR 청약"):
        query = urlencode({"q": topic + " when:7d", "hl": "ko", "gl": "KR", "ceid": "KR:ko"})
        sources.append({"name": "Google News · " + topic, "category": "부동산",
                        "url": "https://news.google.com/rss/search?" + query})
    return sources


def blog_relevance(title: str, summary: str = "") -> int:
    """Zero excludes an article. Headline matches outweigh incidental mentions."""
    headline = _SPACE.sub("", title).upper()
    excerpt = _SPACE.sub("", summary).upper()
    if any(word in headline or word in excerpt for word in _EXCLUDED):
        return 0
    if headline.endswith("-VIETNAM.VN") and not re.search(r"한국|국내|서울|국토부", headline):
        return 0
    # Keep 전세계약, but exclude unrelated references to the whole world.
    headline = re.sub(r"전세계(?!약)", "", headline)
    excerpt = re.sub(r"전세계(?!약)", "", excerpt)
    matches = {word for word in _CORE if word in headline or word in excerpt}
    if not matches:
        return 0
    auction = any(word in headline for word in _AUCTION)
    strong = any(word in headline for word in _STRONG)
    in_title = any(word in headline for word in matches)
    return 15 * auction + 10 * strong + 3 * in_title + min(3, len(matches))
