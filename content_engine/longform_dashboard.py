"""Channel-bound longform operations dashboard; authenticated view, no writes or uploads."""
from datetime import datetime, timezone, timedelta
from html import escape
import json
import re
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .longform_media import TOTAL_LIMIT

CHANNELS = {
    "ko": ("한국어", "UCkiolKmHO1q-jhuq4YNhdCg", "@secondhalf-wisdom-d7t", "30~60분"),
    "ja": ("일본어", "UCVKPpFOHW3oIzwcLltCzODA", "@secondhalf-wisdom-jp", "30~60분"),
    "en": ("영어", "UCfMu8BH0Ppm1ERR0zBwOrGQ", "@secondhalf-wisdom-en", "12~14분"),
    "es": ("스페인어", "UCKAnxgk5D3nW3pJI1XeANGA", "@secondhalf-wisdom-es", "12~14분"),
    "hi": ("힌디어", "UCYqAPLt-qWiHjvm9v1fsFQw", "@secondhalf-wisdom-hi", "12~14분"),
    "id": ("인도네시아어", "UCGr0ixdbZ2LaGi-sf0HQm3w", "@secondhalf-wisdom-id", "12~14분 목표"),
    "ar": ("아랍어", "UCaDeAruzw2eTw2y6o40N8aQ", "@secondhalf-wisdom-ar", "12~14분 목표"),
    "de": ("독일어", "UCKXsfiXr2sodXBbKLZFshWQ", "@secondhalf-wisdom-de", "12~14분 목표"),
    "bn": ("벵골어", "UCv5X41RxNCayVJeks-7Tkmg", "@secondhalf-wisdom-bn", "12~14분 목표"),
    "vi": ("베트남어", "UCMVC3SezOjyv0x5xEvoALOg", "@secondhalf-wisdom-vi", "12~14분 목표"),
    "fr": ("프랑스어", "UCBn5VFgT7HmK97QQtIjAgjw", "@secondhalf-wisdom-fr", "12~14분 목표"),
    "th": ("태국어", "UCd1qWbwDSGvOVpw5YDXsJrA", "@secondhalf-wisdom-th", "12~14분 목표"),
}
# New channels can be individually authorized before their render pipeline is enabled.
PRODUCTION_CHANNELS = tuple(code for code in CHANNELS if code not in {"ar", "th"})
# Retired pt/ta records remain in private storage, but are never selected for production.
VIDEO_PREFIX = "https://www.youtube.com/watch?v="
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
LIMIT = TOTAL_LIMIT
BATCH_BUDGET = 14 * 1024 * 1024
STATUS = {"pending": "제작/검수 대기", "revision": "수정 요청", "approved": "검수 승인",
          "review_ready": "영상 제작 완료", "published": "게시 완료"}
KST = timezone(timedelta(hours=9))
_CACHE = {}
_LOCK = threading.Lock()


def verified_id(url):
    if isinstance(url, str) and url.startswith(VIDEO_PREFIX):
        candidate = url[len(VIDEO_PREFIX):]
        if VIDEO_ID.fullmatch(candidate):
            return candidate
    return None


def number(v):
    return f"{v:,}" if type(v) is int and v >= 0 else "—"


def normalize_count(v):
    if isinstance(v, str) and re.fullmatch(r"[0-9]{1,18}", v):
        return int(v)
    return None


def _get_public(resource, params, token):
    if resource not in {"channels", "videos"}:
        raise ValueError("Unsupported statistics resource")
    url = "https://www.googleapis.com/youtube/v3/" + resource + "?" + urlencode(params)
    with urlopen(Request(url, headers={"Authorization": "Bearer " + token,
                                      "Accept": "application/json"}), timeout=8) as result:
        return json.load(result)


def collect_public_metrics(rows, token_provider, get=_get_public):
    """Use only read-only public data for known channels/video IDs. Never expose a token."""
    ids = {}
    for row in sorted(rows, key=lambda r: r["episode"], reverse=True):
        vid = verified_id(row.get("published_url"))
        if row.get("status") == "published" and row["language"] in CHANNELS and vid:
            ids[vid] = CHANNELS[row["language"]][1]
    ids = dict(list(ids.items())[:50])
    channel_ids = {v[1] for v in CHANNELS.values()}
    token = token_provider()
    result = {"channels": {}, "videos": {}, "at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")}
    response = get("channels", {"part":"statistics", "id":",".join(sorted(channel_ids))}, token)
    for item in response.get("items", []):
        cid = item.get("id")
        if cid not in channel_ids:
            continue
        stats = item.get("statistics") or {}
        result["channels"][cid] = {
            "subscribers": None if stats.get("hiddenSubscriberCount") else normalize_count(stats.get("subscriberCount")),
            "views": normalize_count(stats.get("viewCount")),
        }
    if ids:
        response = get("videos", {"part":"snippet,status,statistics", "id":",".join(ids)}, token)
        for item in response.get("items", []):
            vid = item.get("id")
            if (vid not in ids or (item.get("snippet") or {}).get("channelId") != ids[vid]
                    or (item.get("status") or {}).get("privacyStatus") != "public"):
                continue
            stats = item.get("statistics") or {}
            result["videos"][vid] = {k: normalize_count(stats.get(a)) for k,a in
                                     (("views","viewCount"),("likes","likeCount"),("comments","commentCount"))}
    return result


def cached_metrics(rows, token_provider):
    """At most one refresh per 15 min (including errors); last verified sample is labeled."""
    now = time.monotonic()
    with _LOCK:
        if now - _CACHE.get("attempt", -1e9) >= 900:
            _CACHE["attempt"] = now
            try:
                _CACHE["data"] = collect_public_metrics(rows, token_provider)
                _CACHE["error"] = False
            except Exception:
                # No upstream response, credential or private data in logs/UI.
                _CACHE["error"] = True
        return _CACHE.get("data", {}), _CACHE.get("error", False)


def _link(url, label):
    return '<a href="' + escape(url, quote=True) + '">' + escape(label) + '</a>'


def duration(seconds):
    return f"{seconds//60}분 {seconds%60:02}초" if seconds > 0 else "—"


def mib(size):
    return f"{size / 1024**2:.1f} MiB"


def render(rows, total_bytes, metrics=None, metrics_error=False, *, connections=None, publication_states=None):
    metrics = metrics or {}
    connections = connections or {}
    publication_states = publication_states or {}
    active = [r for r in rows if r["language"] in CHANNELS]
    published = [r for r in active if r["status"] == "published" and verified_id(r.get("published_url"))]
    latest = max((r["episode"] for r in active), default=0)
    korean = next((r for r in active if r["episode"]==latest and r["language"]=="ko"), None)
    approved = bool(korean and korean["status"] in ("approved","published"))
    remaining = max(0, LIMIT - total_bytes)
    initial_complete = all(any(r["episode"] == ep and r["language"] == code for r in published)
                           for ep in range(1, 4) for code in CHANNELS)
    if not korean or not approved:
        next_step = "한국어 검수 승인 대기"
    elif set(CHANNELS).issubset({r["language"] for r in published if r["episode"] == latest}) and (latest < 3 or initial_complete):
        next_step = "다음 회차 한국어 제작"
    elif (latest >= 3 and not initial_complete and
          set(PRODUCTION_CHANNELS).issubset({r["language"] for r in published if r["episode"] == latest})
          and any(code not in PRODUCTION_CHANNELS for code in CHANNELS)):
        next_step = "대체 언어 채널 연결 및 제작 검증"
    elif any(r["language"] != "ko" and r["episode"] == latest and r["status"] == "review_ready" for r in active):
        next_step = "외국어 채널 연결 및 자동 게시"
    elif remaining < BATCH_BUDGET:
        next_step = "저장 공간 확인 후 외국어 제작"
    else:
        next_step = "미제작 외국어 원고 등록 및 품질 검증"
    channels = []
    for code,(lang,cid,handle,length) in CHANNELS.items():
        channel_rows = [r for r in active if r["language"] == code]
        own_public = [r for r in published if r["language"] == code]
        current = next((r for r in channel_rows if r["episode"] == latest), None)
        cstats = metrics.get("channels",{}).get(cid,{})
        state = STATUS.get(current["status"], "확인 필요") if current else "원고 등록 대기"
        if code != "ko" and not current and not approved:
            state = "한국어 승인 대기"
        connection = ""
        if code != "ko":
            if code not in PRODUCTION_CHANNELS:
                state = "신규 언어 제작 준비 중"
            elif current and current["status"] == "review_ready":
                state = publication_states.get((code, latest), "자동 게시 대기" if connections.get(code) else "채널 연결 대기")
            connection = (f'<p class="note">{"자동 게시 연결 완료" if connections.get(code) else "자동 게시 연결 필요"}</p>'
                          + _link("/connections/oauth/youtube-longform-"+code, "채널 다시 연결" if connections.get(code) else "채널 연결"))
        channels.append(f'<section class="channel"><div class="channel-head"><h2>{lang}</h2><span>{escape(length)}</span></div>'
                        f'<p class="handle">{escape(handle)}</p><div class="counts"><div><small>구독자</small><strong>{number(cstats.get("subscribers"))}</strong></div>'
                        f'<div><small>채널 누적 조회수</small><strong>{number(cstats.get("views"))}</strong></div>'
                        f'<div><small>게시 회차</small><strong>{len(own_public)}</strong></div></div>'
                        f'<p class="state">{escape(state)}</p><div class="links">{_link("https://www.youtube.com/channel/"+cid,"채널")}'
                        f'{_link("https://studio.youtube.com/channel/"+cid+"/analytics/tab-overview/period-default","Studio 분석")}</div>{connection}</section>')
    episodes = []
    for ep in sorted({r["episode"] for r in active}, reverse=True):
        ep_rows = [r for r in active if r["episode"]==ep]
        ep_ko = next((r for r in ep_rows if r["language"]=="ko"), None)
        ep_approved = bool(ep_ko and ep_ko["status"] in ("approved","published"))
        trs=[]
        for code,(lang,cid,_,_) in CHANNELS.items():
            candidates=[r for r in ep_rows if r["language"]==code]
            current=max(candidates,key=lambda r:(r["status"]=="published",r["revision"])) if candidates else None
            if not current:
                missing="한국어 승인 대기" if code!="ko" and not ep_approved else "미등록"
                trs.append(f'<tr><th>{lang}</th><td>{missing}</td><td>—</td><td>—</td><td>—</td><td>—</td><td>—</td></tr>')
                continue
            r=current; vid=verified_id(r.get("published_url")); stat=metrics.get("videos",{}).get(vid,{})
            state=STATUS.get(r["status"],"확인 필요")
            if code!="ko" and r["status"]=="review_ready":
                state=publication_states.get((code, ep), "자동 게시 대기" if connections.get(code) else "채널 연결 대기")
            links=[]
            if r["status"]=="published" and vid:
                links.append(_link(VIDEO_PREFIX+vid,"게시 영상"))
                links.append(_link("https://studio.youtube.com/video/"+vid+"/analytics/tab-overview/period-default","영상 분석"))
            size=r["bytes"]
            if size>0:
                path=f'/longform-review/video/{ep}/{r["revision"]}' if code=="ko" else f'/longform-review/international-video/{code}/{ep}/{r["revision"]}'
                links.append(_link(path,"MP4 검수"))
                if code!="ko":
                    links.append(_link(path+"?download=1","다운로드"))
            retention = mib(size) if size>0 else ("원본 정리 완료" if r["status"]=="published" and vid else "—")
            cls="good" if r["status"]=="published" and vid else ""
            trs.append(f'<tr><th>{lang}<small>{escape(r.get("title",""))}</small></th><td><span class="{cls}">{escape(state)}</span></td>'
                       f'<td>{duration(r["duration"])}</td><td>{escape(retention)}</td><td>{number(stat.get("views"))}</td>'
                       f'<td>{number(stat.get("likes"))} / {number(stat.get("comments"))}</td><td><div class="links">{"".join(links) or "—"}</div></td></tr>')
        episodes.append(f'<section class="episode"><h2>제{ep}화 <span>{sum(1 for code in CHANNELS if any(r["language"]==code and r["status"]=="published" and verified_id(r.get("published_url")) for r in ep_rows))}/{len(CHANNELS)} 게시</span></h2>'
                        '<div class="scroll"><table><thead><tr><th>언어 / 제목</th><th>상태</th><th>길이</th><th>원본 저장</th><th>조회수</th><th>좋아요 / 댓글</th><th>링크</th></tr></thead><tbody>'
                        + "".join(trs)+"</tbody></table></div></section>")
    stamp = metrics.get("at","")
    metric_note = ("공개 통계 조회 " + escape(stamp)) if stamp else "공개 통계 미수집"
    if metrics_error:
        metric_note += " · 조회 연결 불가" + (" (마지막 확인값 표시)" if stamp else "")
    percent = min(100, total_bytes*100/LIMIT)
    return f"""<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{len(CHANNELS)}개 채널 운영</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f3f6f9;color:#142737;font:15px system-ui,sans-serif}}main{{max-width:1360px;margin:auto;padding:24px}}nav,.links{{display:flex;flex-wrap:wrap;gap:12px}}a{{color:#2854b6;text-decoration:none;font-weight:650}}a:hover{{text-decoration:underline}}nav{{margin-bottom:24px}}h1{{font-size:30px;margin:0 0 8px}}h2{{font-size:19px;margin:0}}p{{margin:8px 0}}small,.handle,.muted{{color:#657587}}.summary{{display:grid;grid-template-columns:1fr 1fr 1.4fr;gap:12px;margin:20px 0}}.panel,.channel,.episode{{background:#fff;border:1px solid #dce3ea;border-radius:11px;padding:18px}}.summary strong{{display:block;font-size:26px;margin:6px 0}}.bar{{height:8px;border-radius:8px;background:#e6edf2;overflow:hidden}}.bar span{{display:block;height:100%;background:#426f89}}.channels{{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin:20px 0}}.channel-head{{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;align-items:center}}.channel-head span{{font-size:12px;color:#657587}}.handle{{font-size:12px;overflow-wrap:anywhere}}.counts{{display:grid;grid-template-columns:1fr;gap:8px;margin:18px 0}}.counts small,.counts strong{{display:block}}.counts strong{{font-size:20px}}.state,.good{{color:#17694e;font-weight:650}}.episode{{margin:16px 0}}.episode h2 span{{font-size:13px;color:#657587;margin-left:10px}}.scroll{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;margin-top:12px;min-width:880px;text-align:left}}th,td{{vertical-align:top;border-bottom:1px solid #e4e9f0;padding:12px 8px}}thead th{{color:#657587;font-size:13px}}tbody th{{width:29%}}tbody th small{{display:block;font-weight:400;margin-top:4px;overflow-wrap:anywhere}}td .links{{gap:6px 12px}}.note{{font-size:13px;color:#52647a;line-height:1.55}}@media(max-width:1100px){{.channels{{grid-template-columns:repeat(3,minmax(0,1fr))}}}}@media(max-width:650px){{main{{padding:14px}}.summary,.channels{{grid-template-columns:1fr 1fr}}.summary .panel:last-child{{grid-column:1/-1}}.counts strong{{font-size:18px}}}}
</style><main><nav><a href="/">탁자동</a><a href="/longform-review">한국어 검수</a><strong>{len(CHANNELS)}개 채널 운영</strong></nav><h1>인생의 후반전 · 통합 운영</h1><p class="muted">{metric_note} · 클릭률·시청 지속시간은 각 채널 Studio에서 확인</p>
<div class="summary"><div class="panel"><small>총 공개 게시 기록</small><strong>{len(published)}편</strong></div><div class="panel"><small>다음 작업</small><strong style="font-size:20px">{escape(next_step)}</strong><p class="note">외국어는 한국어 승인 후에만 제작 · 신규 7개 언어는 연결 후 렌더러 검증 필요</p></div><div class="panel"><small>비공개 영상 저장 공간</small><strong>{mib(total_bytes)} / {LIMIT // (1024 * 1024)} MiB</strong><div class="bar"><span style="width:{percent:.2f}%"></span></div><p class="note">잔여 {mib(remaining)} · 게시 후 검수용 원본 정리, 게시 영상 및 기록 보존</p></div></div>
<div class="channels">{"".join(channels)}</div>{''.join(episodes) or '<section class="panel">등록된 회차가 없습니다.</section>'}
<p class="note">제작·게시 상태는 탁자동의 확인된 저장 기록입니다. 공개 통계는 YouTube에서 확인 가능한 값만 표시하며, “—”는 미수집입니다. 한국어 공개 게시 완료 후 제작 지원이 활성화된 외국어 채널은 별도 검수 없이 자동 공개됩니다. 신규 언어도 원고 등록 후 순차 제작하며 영상 검증을 통과해야 게시됩니다. 채널별 연결은 최초 한 번 필요하며, 공개 여부 확인 후 게시 완료로 표시합니다. 중국어는 운영 중단 상태로 집계에서 제외합니다.</p></main></html>"""
