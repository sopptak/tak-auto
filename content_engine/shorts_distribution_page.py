"""HTML views for reviewing and approving a single Short for several accounts."""
from html import escape
from urllib.parse import quote

from scripts.review_and_send_short import MODES
from .operator_policies import POLICY_LINKS
from .shorts_distribution import PUBLIC_PLATFORMS

LABELS = {"youtube": "YouTube", "threads": "Threads", "instagram": "Instagram", "tiktok": "TikTok"}
RESULT_LABELS = {
    "sent": "전송 완료", "already_sent": "기존 결과", "inbox_draft": "받은편지함 초안 전달 확인",
    "already_public": "기존 영상 공개 확인", "check_youtube_visibility": "YouTube 공개 상태 확인 필요",
    "check_provider": "플랫폼 결과 미확정", "processing": "TikTok에서 처리 중",
    "no_attempt": "이 영상과 연결 계정의 전송 기록 없음",
    "missing_request_id": "전송 기록은 있으나 접수 ID가 없어 도착 확인 불가",
    "failed": "TikTok이 전송 실패를 확인함", "posted_in_app": "TikTok 앱에서 게시 완료",
    "resume_unavailable": "같은 접수를 이어 보낼 수 없습니다. 상태를 다시 확인하세요.",
}


def controls_script(nonce):
    return f'''<script nonce="{nonce}">
document.addEventListener("click", async (event) => {{
  const copy = event.target.closest("[data-copy-tiktok]");
  if (copy) {{
    const caption = copy.parentElement.querySelector("textarea");
    try {{
      await navigator.clipboard.writeText(caption.value);
      copy.textContent = "게시 문구 복사 완료";
    }} catch {{
      caption.focus();
      caption.select();
    }}
    return;
  }}
  if (event.target.id !== "register") return;
  const file = document.getElementById("mp4").files[0];
  const result = document.getElementById("upload-status");
  if (!file || !file.name.toLowerCase().endsWith(".mp4") || file.size > 100 * 1024 * 1024) {{
    result.textContent = "100MB 이하 MP4를 선택하세요.";
    return;
  }}
  const button = document.getElementById("register");
  button.disabled = true;
  result.textContent = "영상 등록 중…";
  try {{
    const response = await fetch("/media/assets/upload", {{
      method: "POST", credentials: "same-origin",
      headers: {{"Content-Type": "video/mp4", "X-Asset-Filename": encodeURIComponent(file.name),
                "X-TAK-CSRF": event.target.closest("[data-shorts-workspace]").querySelector('input[name="_tak_csrf"]').value}},
      body: file
    }});
    const asset = await response.json();
    if (!response.ok) throw new Error(asset.error || "영상 등록에 실패했습니다.");
    const list = document.getElementById("asset");
    list.add(new Option(asset.filename, asset.asset_id, true, true));
    result.textContent = "등록 완료. 대상과 문구를 선택하세요.";
  }} catch (error) {{
    result.textContent = error.message;
  }} finally {{
    button.disabled = false;
  }}
}});
document.addEventListener("submit", async (event) => {{
  const form = event.target;
  if (!["/shorts-distribution/review", "/shorts-distribution/approve"].includes(form.getAttribute("action"))) return;
  event.preventDefault();
  const data = new FormData(form, event.submitter);
  const payload = {{}};
  for (const key of new Set(data.keys())) payload[key] = data.getAll(key);
  const button = event.submitter || form.querySelector("button[type=submit]");
  button.disabled = true;
  try {{
    const cover = form.querySelector("[data-shorts-cover]")?.files[0];
    if (cover && [null, "public", "daily_public"].includes(data.get("mode"))) {{
      if (!["image/jpeg", "image/png"].includes(cover.type) || cover.size > 2 * 1024 * 1024)
        throw new Error("2MB 이하 JPG 또는 PNG 파일을 선택하세요.");
      if (!data.get("asset")) throw new Error("썸네일을 등록할 영상을 먼저 선택하세요.");
      const uploaded = await fetch("/shorts-distribution/cover-upload", {{
        method: "POST", credentials: "same-origin", body: cover,
        headers: {{"Content-Type": cover.type, "X-TAK-CSRF": data.get("_tak_csrf"), "X-Asset-ID": data.get("asset")}}
      }});
      const result = await uploaded.json();
      if (!uploaded.ok) throw new Error(result.error || "썸네일을 등록하지 못했습니다.");
      payload.cover_id = [result.cover_id];
    }}
    const response = await fetch(form.getAttribute("action"), {{
      method: "POST", credentials: "same-origin",
      headers: {{"Content-Type": "application/json", "X-TAK-CSRF": data.get("_tak_csrf")}},
      body: JSON.stringify(payload)
    }});
    const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
    const main = parsed.querySelector("[data-shorts-workspace]");
    if (!main) throw new Error("검토 화면을 다시 열어 주세요.");
    form.closest("[data-shorts-workspace]").replaceWith(document.importNode(main, true));
  }} catch (error) {{
    let notice = form.querySelector("[role=alert]");
    if (!notice) {{
      notice = document.createElement("p");
      notice.setAttribute("role", "alert");
      form.append(notice);
    }}
    notice.textContent = error.message;
  }} finally {{
    button.disabled = false;
  }}
}});
</script>'''

def _cover_input():
    return ('<label>썸네일 이미지 <input type="file" data-shorts-cover accept="image/jpeg,image/png"></label>'
            '<small>선택 사항 · JPG/PNG 2MB 이하 · 세로 9:16 권장</small>')


def page(body, *, nonce):
    return f'''<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>쇼츠 배포 검토</title>
<style>
:root{{font:16px/1.55 system-ui;color:#132521;background:#f4f7f5}}
body{{margin:0}}main{{max-width:720px;margin:auto;padding:28px 20px 56px}}
a{{color:#155c48}}section,fieldset{{background:#fff;border:1px solid #cbdad3;border-radius:12px;padding:16px;margin:16px 0}}
h1{{font-size:1.8rem;margin:12px 0}}h2{{font-size:1.1rem}}label,small{{display:block;margin:8px 0}}
input:not([type=checkbox]),select,textarea{{font:inherit;max-width:100%;padding:8px;box-sizing:border-box;width:100%}}
button{{font:inherit;background:#155c48;border:0;border-radius:7px;color:white;padding:10px 16px;cursor:pointer}}
button:disabled{{opacity:.5}}video{{display:block;max-height:52vh;max-width:100%;background:#142621}}
</style><main><a href="/youtube-shorts">유튜브 쇼츠로 돌아가기</a>
<h1>쇼츠 배포 검토</h1><div data-shorts-workspace>{body}</div><footer>{POLICY_LINKS}</footer></main>{controls_script(nonce)}</html>'''


def _daily_news_card(daily_news, configs, csrf):
    if not daily_news:
        return "<section><h2>오늘의 1분뉴스</h2><p>오늘 검토할 뉴스 영상이 없습니다.</p></section>"
    missing = [LABELS[key] for key in PUBLIC_PLATFORMS if key not in configs]
    if missing:
        action = f'<p>연결이 필요한 계정 · {escape(", ".join(missing))}</p>'
    else:
        action = f'''<form action="/shorts-distribution/review" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="asset" value="{escape(daily_news["asset_id"], quote=True)}">
{_cover_input()}
<button type="submit" name="mode" value="daily_public">오늘 뉴스 배포 검토</button></form>'''
    return f'''<section><h2>{escape(daily_news["title"])}</h2>
<p>뉴스 {daily_news["article_count"]}건 · 영상 1편 · 검토 가능</p>
<p>검토 후 YouTube·Threads·Instagram에 공개 게시</p>{action}</section>'''


def selection(assets, configs, csrf, message="", *, daily_news=None):
    items = ['<option value="">등록된 MP4를 선택하세요</option>']
    items.extend(f'<option value="{escape(asset.asset_id, quote=True)}">{escape(asset.filename)}</option>'
                 for asset in assets)
    checks = []
    for key, label in LABELS.items():
        if key in configs:
            account = escape(configs[key]["name"])
            checks.append(f'<label><input type="checkbox" name="target" value="{key}"> '
                          f'<b>{label}</b> · {account}<small>{escape(MODES[key])}</small></label>')
        else:
            checks.append(f'<label><input type="checkbox" disabled> <b>{label}</b>'
                          ' <small>계정 연결 또는 전송 권한 필요</small></label>')
    notice = f'<p role="alert">{escape(message)}</p>' if message else ""
    public_disabled = "" if all(key in configs for key in PUBLIC_PLATFORMS) else " disabled"
    return f'''{notice}{_daily_news_card(daily_news, configs, csrf)}<details>
<summary>쇼츠 배포 사용법</summary>
<ol>
<li><b>영상 등록</b>에서 100MB 이하 MP4를 등록하고 제목과 설명을 입력합니다.</li>
<li><b>일괄 공개 검토</b>를 누르면 YouTube·Threads·Instagram이 선택됩니다. 원하는 채널만 보낼 때는 대상을 체크하고 <b>전송 전 검토</b>를 누릅니다.</li>
<li>미리보기에서 영상과 계정, 공개 범위를 확인한 뒤 승인합니다. 기존 YouTube 영상의 공개 전환에는 해당 채널의 영상 수정 권한이 필요합니다.</li>
<li>TikTok을 선택하면 초안으로 전송합니다. 휴대폰에서 같은 계정으로 TikTok 앱 <b>받은편지함</b>을 열거나, 같은 파일을 선택해 <b>TikTok 초안 상태 확인</b>을 누릅니다. 상태 확인은 재전송하지 않습니다.</li>
</ol>
</details><section><h2>영상</h2>
<label for="mp4">새 MP4 등록</label><input id="mp4" type="file" accept="video/mp4,.mp4">
<button id="register" type="button">등록</button><p id="upload-status" role="status"></p></section>
<form action="/shorts-distribution/review" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<label for="asset">등록된 영상</label><select id="asset" name="asset" required>{"".join(items)}</select>
{_cover_input()}
<label for="title">제목</label><input id="title" name="title" required maxlength="100">
<label for="caption">공통 설명</label><textarea id="caption" name="caption" maxlength="2200" rows="4"></textarea>
<fieldset><legend>전송 대상</legend>{"".join(checks)}</fieldset>
<button type="submit">전송 전 검토</button>
<button type="submit" name="mode" value="public"{public_disabled}>일괄 공개 검토</button>
<button type="submit" name="mode" value="tiktok_status" formnovalidate>TikTok 초안 상태 확인</button>
<button type="submit" name="mode" value="tiktok_latest_status" formnovalidate>최근 TikTok 접수 조회</button>
<p>YouTube · Threads · Instagram 게시를 한 번에 승인합니다. TikTok을 선택하면 받은편지함 초안도 함께 전송합니다.</p></form>'''


def confirmation(draft, ticket, csrf):
    public = draft.get("mode") in {"public", "daily_public"}
    modes = {**MODES, "youtube": "새 영상 공개 업로드 또는 기존 영상 공개 전환"} if public else MODES
    if draft.get("mode") == "daily_public":
        modes["youtube"] = "검토 영상 공개 업로드"
    label = "일괄 공개 게시 승인" if public else "선택한 플랫폼 승인 및 전송"
    replacement = ""
    if draft.get("tiktok_replacement_id"):
        label = "TikTok 새 접수 1건 승인"
        replacement = f'<p>기존 접수 {escape(draft["tiktok_replacement_id"])}을 유지하고 이 영상의 TikTok 초안을 한 건 새로 접수합니다.</p>'
    items = "".join(f'<li><b>{LABELS[key]}</b> · {escape(account["name"])}'
                    f'<small>{escape(modes[key])}</small></li>'
                    for key, account in draft["accounts"].items())
    url = f'/shorts-distribution/media/{quote(draft["asset_id"], safe="")}'
    cover = ""
    if draft.get("cover_id"):
        cover_url = f'/shorts-distribution/cover/{quote(draft["asset_id"], safe="")}/{quote(draft["cover_id"], safe="")}.jpg'
        cover = (f'<figure><img src="{cover_url}" alt="게시용 썸네일" width="180" '
                 'style="max-width:100%;max-height:320px;object-fit:contain"><figcaption>게시용 썸네일</figcaption></figure>'
                 '<p>선택한 YouTube·Instagram에 적용합니다. Threads는 영상 프레임을 사용하고 '
                 'TikTok은 초안을 연 뒤 앱에서 표지를 선택합니다.</p>')
    return f'''<section><h2>{escape(draft["title"])}</h2>
<p>{escape(draft["filename"])}</p><video controls preload="metadata" src="{url}"></video>
{cover}<p>{escape(draft["caption"]).replace(chr(10), "<br>")}</p><ul>{items}</ul>{replacement}</section>
<form action="/shorts-distribution/approve" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">
<label><input type="checkbox" name="confirm" value="yes" required>
영상과 대상 계정, 공개 범위를 확인했으며 표시된 작업을 승인합니다.</label>
<button type="submit">{label}</button> <a href="/shorts-distribution">다시 선택</a>
</form>'''


def _result_text(row):
    parts = [RESULT_LABELS[row["state"]]]
    if row.get("id"):
        parts.append(f'접수 ID {escape(str(row["id"]))}')
    if row.get("reason"):
        parts.append(f'오류 코드 {escape(str(row["reason"]))}')
    if row.get("cover") == "applied":
        parts.append("썸네일 적용")
    if row.get("cover") == "needs_check":
        parts.append("썸네일 적용 확인 필요")
    if row.get("cover") == "existing":
        parts.append("기존 게시물 표지 유지")
    if row.get("uploaded_bytes") is not None:
        parts.append(f'TikTok 수신 용량 {row["uploaded_bytes"]:,}바이트')
    if row.get("upload_host"):
        parts.append(f'업로드 호스트 {escape(str(row["upload_host"]))}')
    return " · ".join(parts)


def _tiktok_status_form(asset_id, csrf, *, can_resume=False):
    resume = ('<button type="submit" name="mode" value="tiktok_resume">같은 접수 이어 보내기</button>'
              if can_resume else "")
    return f'''<form action="/shorts-distribution/review" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="asset" value="{escape(asset_id, quote=True)}">
<button type="submit" name="mode" value="tiktok_status">TikTok 초안 상태 확인</button>{resume}</form>'''


def tiktok_status(asset, result, csrf):
    if asset is None:
        return f'''<section><h2>TikTok 초안 상태</h2>
<p>최근 접수 조회</p><p role="status">{_result_text(result)}</p>
<form action="/shorts-distribution/review" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<button type="submit" name="mode" value="tiktok_latest_status">최근 TikTok 접수 다시 조회</button></form>
</section><a href="/#shorts-workspace">쇼츠 배포 검토로 돌아가기</a>'''
    missing = "<p>이전 접수에 업로드 주소가 저장되지 않아 이어 보낼 수 없습니다.</p>" if result.get("session_missing") else ""
    replacement = ""
    if result.get("can_replace"):
        replacement = f'''<form action="/shorts-distribution/review" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="asset" value="{escape(asset.asset_id, quote=True)}">
<label for="tiktok-replacement-title">새 접수 제목</label>
<input id="tiktok-replacement-title" name="title" maxlength="100" required>
<button type="submit" name="mode" value="tiktok_replacement">TikTok 새 접수 검토</button></form>'''
    return f'''<section><h2>TikTok 초안 상태</h2>
<p>{escape(asset.filename)}</p><p role="status">{_result_text(result)}</p>
{missing}{_tiktok_status_form(asset.asset_id, csrf, can_resume=result.get('can_resume', False))}
{replacement}</section>
<a href="/#shorts-workspace">쇼츠 배포 검토로 돌아가기</a>'''


def receipt(results, *, asset_id="", csrf="", draft=None):
    items = "".join(f'<li><b>{LABELS[key]}</b> · {_result_text(row)}</li>' for key, row in results.items())
    recheck = _tiktok_status_form(asset_id, csrf) if asset_id and "tiktok" in results else ""
    tiktok = ""
    if draft and "tiktok" in results:
        caption = draft.get("caption") or draft["title"]
        if draft.get("cover_id"):
            path = f'/shorts-distribution/cover/{quote(asset_id, safe="")}/{quote(draft["cover_id"], safe="")}.jpg'
            cover = f'<p><a href="{path}" download="tiktok-cover.jpg">등록한 썸네일 내려받기</a></p>'
        else:
            cover = ""
        tiktok = ('<h3>TikTok 앱에서 게시 마무리</h3>'
                  '<p>초안 전달이 확인되면 TikTok 앱 받은편지함에서 초안을 열고 공개 범위를 선택하세요.</p>'
                  f'<div><label>붙여넣을 게시 문구<textarea readonly rows="3">{escape(caption)}</textarea></label>'
                  '<button type="button" data-copy-tiktok>게시 문구 복사</button></div>' + cover)
    return f'<section><h2>플랫폼별 결과</h2><ul>{items}</ul>{recheck}{tiktok}</section><a href="/shorts-distribution">다른 영상 검토</a>'
