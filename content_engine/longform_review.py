"""Private editorial review for long-form videos; never publishes or uploads."""
from datetime import date, datetime, timedelta, timezone
from html import escape
import json
from urllib.parse import urlsplit

FIELDS = {"title": 200, "benchmark": 12000, "script": 60000, "description": 8000,
          "keywords": 2000, "chapters": 8000, "pinned_comment": 2000, "qa": 8000,
          "video_url": 2000, "thumbnail_url": 2000}
STATUSES = {"pending": "검수 대기", "revision": "수정 요청", "approved": "검수 승인", "published": "게시 완료"}


def valid_duration(episode, seconds):
    return type(seconds) is int and (1800 <= seconds <= 3600 or episode >= 5 and 600 <= seconds <= 900)


def _url(value):
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise ValueError("자료 링크는 올바른 HTTPS 주소여야 합니다.") from None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or any(c.isspace() for c in value):
        raise ValueError("자료 링크는 올바른 HTTPS 주소여야 합니다.")
    return value


def register(records, raw):
    """Register a package or replace one episode explicitly, retaining review history."""
    try:
        p = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("제작 패키지 JSON 형식을 확인하세요.") from None
    if not isinstance(p, dict) or type(p.get("episode")) is not int or not 1 <= p["episode"] <= 100000:
        raise ValueError("episode는 1 이상의 정수여야 합니다.")
    try:
        day = date.fromisoformat(p.get("date", "")).isoformat()
    except (TypeError, ValueError):
        raise ValueError("date는 YYYY-MM-DD 형식이어야 합니다.") from None
    duration = p.get("duration_seconds", 0)
    if type(duration) is not int or duration != 0 and not valid_duration(p["episode"], duration):
        raise ValueError("완성 영상은 30~60분, 5화부터는 10~15분도 가능합니다. 미완성은 0초로 입력하세요.")
    item = {"episode": p["episode"], "date": day, "duration_seconds": duration}
    for key, limit in FIELDS.items():
        val = p.get(key, "")
        if not isinstance(val, str) or len(val) > limit:
            raise ValueError(f"{key} 항목의 형식 또는 길이를 확인하세요.")
        item[key] = val.strip()
    if not item["title"] or not item["script"]:
        raise ValueError("제목과 원고가 필요합니다.")
    if p.get("format") == "short" and item["episode"] >= 5:
        item["format"] = "short"
    if "cover_lines" in p:
        lines = p["cover_lines"]
        if not isinstance(lines, list) or len(lines) != 3 or not all(
                isinstance(s, str) and 1 <= len(s.strip()) <= 14 for s in lines):
            raise ValueError("썸네일 문구는 14자 이내로 세 줄을 입력하세요.")
        item["cover_lines"] = [s.strip() for s in lines]
    for key in ("video_url", "thumbnail_url"):
        item[key] = _url(item[key])
    existing = next((r for r in records if r["episode"] == item["episode"]), None)
    if existing and (existing["status"] == "published" or existing.get("publish_state")):
        raise ValueError("게시 요청 또는 완료한 회차는 덮어쓸 수 없습니다.")
    if existing and p.get("replace") is not True:
        raise ValueError("이미 등록된 회차입니다. 수정본 등록은 replace를 true로 지정하세요.")
    item.update(status="pending", revision=(existing or {}).get("revision", 0) + 1,
                history=list((existing or {}).get("history", [])), note="")
    if existing:
        item["history"].append({"status": "pending", "note": "수정본 등록", "at": _now()})
    return sorted([r for r in records if r["episode"] != item["episode"]] + [item], key=lambda r: r["episode"], reverse=True)


def _now():
    return datetime.now(timezone.utc).isoformat()


def review(records, episode, revision, status, note, published_url=""):
    if status not in {"approved", "revision", "published"} or len(note) > 4000:
        raise ValueError("검수 상태 또는 의견을 확인하세요.")
    result = [dict(r) for r in records]
    item = next((r for r in result if r["episode"] == episode), None)
    if not item or item["revision"] != revision:
        raise ValueError("최신 회차를 다시 열어 검수하세요.")
    if item["status"] == "published" or item.get("publish_state"):
        raise ValueError("이미 게시 요청 또는 완료한 회차입니다.")
    if status == "approved" and (not item["video_url"] or not item["thumbnail_url"] or not item["duration_seconds"]):
        raise ValueError("영상, 썸네일과 실제 재생시간을 모두 등록한 후 승인하세요.")
    if status == "revision" and not note.strip():
        raise ValueError("수정 의견을 입력하세요.")
    if status == "published":
        if item["status"] != "approved" or not _url(published_url):
            raise ValueError("검수 승인 후 직접 게시한 영상 링크를 입력하세요.")
        item["published_url"] = published_url
    item.update(status=status, note=note.strip(), history=list(item.get("history", [])))
    item["history"].append({"status": status, "note": note.strip(), "at": _now()})
    return result


def _history_time(value):
    """Display persisted UTC timestamps in Korea Standard Time."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    except (AttributeError, TypeError, ValueError, OverflowError):
        return "시간 확인 불가"


def _link(url, label):
    try:
        url = _url(url)
    except ValueError:
        url = ""
    return f'<a class="btn" href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{escape(label)}</a>' if url else f'<span class="missing">{escape(label)} 미등록</span>'


def page(records, csrf, error="", *, auto_mode=False, connected=False):
    if auto_mode:
        from . import longform_publish as publishing
    connection_panel = ('<p class="publication-note">롱폼 전용 채널 연결 완료 · 인생의 후반전 - 삶의 지혜</p>' if connected else '<p class="publication-note">롱폼 전용 채널 연결 필요. 연결 후 검수 승인한 영상만 자동 공개 게시합니다. <a class="btn" href="/connections/oauth/youtube-longform">롱폼 채널 연결</a></p>') if auto_mode else ""
    counts = {k: sum(r["status"] == k for r in records) for k in STATUSES}
    stats = "".join(f'<div><small>{v}{" (게시 대기/처리)" if k == "approved" and auto_mode else " (미게시)" if k == "approved" else ""}</small><strong>{counts[k]}</strong></div>' for k,v in STATUSES.items())
    cards = []
    labels = {"benchmark":"벤치마킹 및 주제 선정", "script":"전체 원고", "description":"게시 설명", "keywords":"키워드·해시태그", "chapters":"챕터", "pinned_comment":"고정 댓글", "qa":"자체 검수"}
    for r in records:
        detail = "".join(f'<details><summary>{label}</summary><pre>{escape(r.get(key, "") or "미등록")}</pre></details>' for key,label in labels.items())
        history = "".join(f'<li class="history-item"><time>{escape(_history_time(h.get("at")))}</time><span><strong>{STATUSES.get(h["status"], "")}</strong> · {escape(h["note"])}</span></li>' for h in r.get("history", []))
        status_label = "검수 승인 · 미게시" if r["status"] == "approved" else STATUSES[r["status"]]
        publication_note = '<p class="publication-note">검수 승인 완료 · 이 승인은 유튜브 게시를 실행하지 않습니다. 직접 게시한 후 영상 URL을 입력하여 게시 완료를 기록하세요.</p>' if r["status"] == "approved" else ""
        actions = ""
        if auto_mode:
            state = r.get("publish_state")
            if state:
                status_label = publishing.label(state)
                publication_note = '<p class="publication-note">' + escape(publishing.label(state)) + (' · ' + escape(r.get("publish_error", "")) if r.get("publish_error") else "") + '</p>'
                if r.get("youtube_video_id") and r["status"] != "published":
                    publication_note += '<p>' + _link("https://studio.youtube.com/video/" + r["youtube_video_id"] + "/edit", "YouTube 처리 상태") + '</p>'
            elif r["status"] == "approved":
                publication_note = '<p class="publication-note">이전에 승인한 회차입니다. 공개 게시 버튼을 누르면 롱폼 채널에 게시를 요청합니다.</p>'
        if auto_mode and r["status"] != "published" and not r.get("publish_state"):
            btn = "공개 게시 시작" if r["status"] == "approved" else "검수 승인 및 공개 게시"
            if r["episode"] >= 4:
                btn = "한국어 완성본 승인 · 공개 게시"
                publication_note = ("이 회차의 한국어 영상을 공개합니다. 힌디어는 한국어 공개 확인 후 제작합니다."
                                    if r.get("video_url") else "한국어 완성본 제작 중입니다.")
                if r.get("video_url"):
                    publication_note += f'<video controls preload="metadata" style="width:100%;max-width:860px" poster="{escape(r["thumbnail_url"])}" src="{escape(r["video_url"])}"></video>'
            actions = f'''<form action="/longform-review/decision" method="post"><input type="hidden" name="_tak_csrf" value="{escape(csrf)}"><input type="hidden" name="episode" value="{r['episode']}"><input type="hidden" name="revision" value="{r['revision']}"><label>검수 의견<textarea name="note" maxlength="4000" rows="3">{escape(r['note'])}</textarea></label><div class="buttons"><button name="status" value="approve_publish">{btn}</button><button class="secondary" name="status" value="revision">수정 요청</button></div></form>'''
            if r["episode"] >= 4 and not r.get("video_url"):
                actions = ""
        elif not auto_mode and r["status"] != "published":
            publish = '<label>직접 게시한 영상 URL<input name="published_url" type="url"></label><button name="status" value="published">직접 게시 완료 기록</button>' if r["status"] == "approved" else ''
            approve = '<button name="status" value="approved">검수 승인 (게시 안 됨)</button>' if r["status"] != "approved" else ''
            actions = f'''<form action="/longform-review/decision" method="post"><input type="hidden" name="_tak_csrf" value="{escape(csrf)}"><input type="hidden" name="episode" value="{r['episode']}"><input type="hidden" name="revision" value="{r['revision']}"><label>검수 의견<textarea name="note" maxlength="4000" rows="3">{escape(r['note'])}</textarea></label><div class="buttons">{approve}<button class="secondary" name="status" value="revision">수정 요청</button>{publish}</div></form>'''
        if r["status"] == "published" and r.get("video_released_at") and not r.get("video_url"):
            publication_note += '<p class="publication-note">공개 게시 확인 후 검수용 MP4를 정리했습니다. 게시 링크에서 시청할 수 있습니다.</p>'
        cards.append(f'''<article><header><small>제 {r['episode']}화 · {escape(r['date'])} · 수정본 {r['revision']}</small><span class="badge">{escape(status_label)}</span></header><h2>{escape(r['title'])}</h2><p>{r['duration_seconds']//60}분 {r['duration_seconds']%60}초 · 한국어</p><div class="buttons">{_link(r['video_url'], '영상 검수')}{_link(r['thumbnail_url'], '썸네일 확인')}{_link(r.get('published_url',''), '게시 링크') if r['status'] == 'published' else ''}</div>{publication_note}{detail}{actions}<details><summary>검수 이력 (한국시간)</summary><ul class="history">{history or '<li>아직 없습니다.</li>'}</ul></details></article>''')
    intro = "한국어 완성본을 검토한 후 승인하세요. 한국어 공개가 확인되면 힌디어 제작 대상이 됩니다." if auto_mode else "제작 결과 확인 → 검수 승인 또는 수정 요청 → 직접 게시. 이 화면에서는 유튜브로 전송하지 않습니다."
    example = json.dumps(dict(episode=1,date="2026-12-26",title="",duration_seconds=0,video_url="",thumbnail_url="",benchmark="",script="",description="",keywords="",chapters="",pinned_comment="",qa=""), ensure_ascii=False, indent=2)
    return f'''<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>롱폼 검수 · 탁자동</title><style>
    *{{box-sizing:border-box}}body{{margin:0;background:#f2f5f9;color:#203044;font:16px system-ui,sans-serif}}main{{max-width:1040px;margin:auto;padding:20px}}nav{{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px}}nav a{{color:#3157c8;text-decoration:none;font-weight:700}}h1{{margin:0;font-size:28px}}h2{{margin:8px 0}}.stats{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:20px 0}}.stats div,article,.panel{{background:white;border:1px solid #dbe2ec;border-radius:12px;padding:18px}}.stats strong{{display:block;font-size:28px}}small,.missing{{color:#52647a}}article{{margin:14px 0}}article header{{display:flex;justify-content:space-between;gap:10px;align-items:center}}.badge{{background:#e5edf9;color:#294b9c;border-radius:30px;padding:6px 12px;font-weight:700}}label{{display:grid;gap:6px;margin-top:12px}}textarea,input{{width:100%;font:inherit;border:1px solid #a9b5c4;border-radius:8px;padding:10px}}.buttons{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:12px 0}}button,.btn{{background:#3157c8;color:white;padding:11px 16px;border:0;border-radius:8px;font:inherit;font-weight:700;text-decoration:none;cursor:pointer}}button.secondary{{background:white;color:#3157c8;border:1px solid #3157c8}}details{{border-top:1px solid #e0e7ee;padding:12px 0}}summary{{cursor:pointer;font-weight:700}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.65}}.publication-note{{background:#f1f6ff;color:#294b9c;padding:12px 14px;border-radius:8px;line-height:1.5}}.history{{list-style:none;padding:0;margin:10px 0}}.history-item{{display:flex;gap:12px;padding:9px 0;border-bottom:1px solid #e0e7ee;align-items:baseline;flex-wrap:wrap}}.history-item time{{font-variant-numeric:tabular-nums;color:#52647a;white-space:nowrap;min-width:145px}}.history-item span{{flex:1;min-width:180px;overflow-wrap:anywhere}}.alert{{color:#a91f24;background:#fff1f2;padding:14px;border-radius:8px}}@media(max-width:560px){{main{{padding:12px}}.stats{{grid-template-columns:1fr 1fr}}article,.panel{{padding:12px}}}}
    </style><main><nav><a href="/">탁자동</a><a href="/#blog-workspace">블로그 원고</a><a href="/#shorts-workspace">쇼츠 올리기</a><strong>롱폼 검수</strong><a href="/longform-review/international">12개 채널 운영</a></nav><h1>인생의 후반전 · 롱폼 검수</h1><p>{intro}</p>{connection_panel}{f'<p class="alert" role="alert">{escape(error)}</p>' if error else ''}<section class="stats">{stats}</section><section class="panel"><details><summary>제작 결과 등록</summary><p>자동 제작 보고서의 JSON을 붙여넣고 저장하세요. 영상과 썸네일 URL은 비공개 접근 권한을 유지하세요.</p><form action="/longform-review/register" method="post"><input type="hidden" name="_tak_csrf" value="{escape(csrf)}"><label>제작 패키지 JSON<textarea name="package" rows="12" required placeholder="{escape(example,quote=True)}"></textarea></label><button type="submit">등록</button></form></details></section>{''.join(cards) or '<article><h2>등록된 롱폼이 없습니다.</h2><p>첫 제작 결과가 도착하면 위에서 등록하세요.</p></article>'}</main></html>'''
