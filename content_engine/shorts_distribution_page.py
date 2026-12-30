"""HTML views for reviewing and approving a single Short for several accounts."""
from html import escape
from urllib.parse import quote

from scripts.review_and_send_short import MAX_COMMON_CAPTION, MAX_THREADS_CAPTION, MODES
from .operator_policies import POLICY_LINKS
from .shorts_distribution import PUBLIC_MODES, PUBLIC_PLATFORMS, TIKTOK_FEATURES, TIKTOK_PRIVACY

LABELS = {"youtube": "YouTube", "threads": "Threads", "instagram": "Instagram", "tiktok": "TikTok"}
RESULT_LABELS = {
    "sent": "전송 완료", "already_sent": "기존 결과", "already_public": "기존 영상 공개 확인",
    "check_youtube_visibility": "YouTube 공개 상태 확인 필요", "check_provider": "플랫폼 결과 미확정",
    "processing": "플랫폼에서 처리 중", "failed": "전송 실패",
    "manual": "기존 수동 게시 기록 · 중복 전송 차단", "posted": "게시 완료",
    "scheduled": "예약 확인",
    "no_attempt": "이 영상의 접수 기록 없음",
    "ready_to_publish": "영상 처리 완료 · 기존 접수로 게시 가능",
}


def controls_script(nonce):
    return f'''<script nonce="{nonce}">
async function responseError(response, fallback) {{
  if ((response.headers.get("Content-Type") || "").includes("application/json")) {{
    const result = await response.json();
    if (result.error) return result.error;
  }}
  if (response.status === 401 || response.status === 403) return "로그인 상태를 확인하고 쇼츠 화면을 다시 열어 주세요.";
  if (response.status === 413) return "파일이 너무 큽니다. 작은 MP4로 다시 시도해 주세요.";
  return fallback;
}}
async function registerVideo(file, csrf) {{
  if (!file.name.toLowerCase().endsWith(".mp4") || !file.size || file.size > 100 * 1024 * 1024) {{
    throw new Error("100MB 이하 MP4를 선택하세요.");
  }}
  const response = await fetch("/media/assets/upload", {{
    method: "POST", credentials: "same-origin",
    headers: {{"Content-Type": "video/mp4", "X-Asset-Filename": encodeURIComponent(file.name), "X-TAK-CSRF": csrf}},
    body: file
  }});
  if (!response.ok) throw new Error(await responseError(response, "영상 등록에 실패했습니다."));
  return response.json();
}}
document.addEventListener("input", (event) => {{
  const input = event.target;
  const opening = input.form?.elements.namedItem("opening_title");
  if (!opening) return;
  if (input === opening) opening.dataset.edited = "yes";
  if (input.name !== "title" || opening.dataset.edited) return;
  const title = input.value.trim();
  const lead = title.split(/[?|｜!]/)[0].trim();
  opening.value = title.length <= 22 ? title : lead && lead.length <= 22 ? lead
    : title.slice(0, 21).replace(/\\s+\\S*$/, "") + "…";
}});
document.addEventListener("submit", async (event) => {{
  const form = event.target;
  if (!["/shorts-distribution/review", "/shorts-distribution/approve"].includes(form.getAttribute("action"))) return;
  event.preventDefault();
  const button = event.submitter || form.querySelector("button[type=submit]");
  if (button.disabled) return;
  const data = new FormData(form, button);
  const payload = {{}};
  for (const key of new Set(data.keys())) payload[key] = data.getAll(key);
  const notice = form.querySelector("[role=alert]");
  const uploadStatus = form.querySelector("[data-video-status]");
  if (notice) notice.textContent = "";
  button.disabled = true;
  const progress = form.querySelector("[data-approval-status]");
  if (progress) progress.textContent = data.get("mode") === "retry_youtube_cover"
    ? "YouTube 영상 처리 상태를 확인하는 중입니다…" : "게시와 썸네일 결과를 확인하는 중입니다…";
  try {{
    if (data.get("mode") === "buffer_connect" && /[•…]|[*]{{3,}}|<redacted>/.test(data.get("buffer_key"))) {{
      throw new Error("가려진 키가 입력됐습니다. Buffer에서 원본 API 키를 복사해 주세요.");
    }}
    if (data.get("mode") === "public_selected" && !data.has("target")) {{
      throw new Error("게시할 채널을 하나 이상 선택하세요.");
    }}
    const input = form.querySelector("[data-new-video]");
    const list = form.querySelector('select[name="asset"]');
    const file = input?.files[0];
    if (file) {{
      uploadStatus.textContent = "영상 등록 중…";
      const asset = await registerVideo(file, data.get("_tak_csrf"));
      list.add(new Option(asset.filename, asset.asset_id, true, true));
      input.value = "";
      data.set("asset", asset.asset_id);
      payload.asset = [asset.asset_id];
      uploadStatus.textContent = "영상 등록 완료 · " + asset.filename;
    }}
    if (list && !data.get("asset")) throw new Error("MP4를 선택하거나 등록된 영상을 골라 주세요.");
    const cover = form.querySelector("[data-shorts-cover]")?.files[0];
    if (cover && [null, "public", "daily_public", "public_selected"].includes(data.get("mode"))) {{
      if (!["image/jpeg", "image/png"].includes(cover.type) || cover.size > 2 * 1024 * 1024)
        throw new Error("2MB 이하 JPG 또는 PNG 파일을 선택하세요.");
      if (!data.get("asset")) throw new Error("썸네일을 등록할 영상을 먼저 선택하세요.");
      const uploaded = await fetch("/shorts-distribution/cover-upload", {{
        method: "POST", credentials: "same-origin", body: cover,
        headers: {{"Content-Type": cover.type, "X-TAK-CSRF": data.get("_tak_csrf"), "X-Asset-ID": data.get("asset")}}
      }});
      if (!uploaded.ok) throw new Error(await responseError(uploaded, "썸네일을 등록하지 못했습니다."));
      const result = await uploaded.json();
      payload.cover_id = [result.cover_id];
    }}
    if (data.get("mode") === "public_selected" && data.get("opening_title"))
      uploadStatus.textContent = "첫 화면에 제목을 넣고 있습니다. 잠시만 기다려 주세요.";
    const response = await fetch(form.getAttribute("action"), {{
      method: "POST", credentials: "same-origin",
      headers: {{"Content-Type": "application/json", "X-TAK-CSRF": data.get("_tak_csrf")}},
      body: JSON.stringify(payload)
    }});
    const parsed = new DOMParser().parseFromString(await response.clone().text(), "text/html");
    const main = parsed.querySelector("[data-shorts-workspace]");
    if (!main && response.status === 403)
      throw new Error("검토 세션이 만료됐습니다. 새 화면에서 게시 기록을 확인한 후 다시 검토하세요.");
    if (!main) throw new Error(await responseError(response, "검토 화면을 다시 열어 주세요."));
    if (!response.ok) throw new Error(main.querySelector('[role="alert"]')?.textContent || "요청을 완료하지 못했습니다.");
    const next = document.importNode(main, true);
    form.closest("[data-shorts-workspace]").replaceWith(next);
    next.querySelector("h2")?.focus();
  }} catch (error) {{
    if (uploadStatus) uploadStatus.textContent = "";
    let errorNotice = notice;
    if (!errorNotice) {{
      errorNotice = document.createElement("p");
      errorNotice.setAttribute("role", "alert");
      form.append(errorNotice);
    }}
    errorNotice.textContent = error.message;
    if (progress) progress.textContent = "";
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
<meta name="viewport" content="width=device-width, initial-scale=1"><title>쇼츠 올리기</title>
<style>
:root{{font:16px/1.55 system-ui;color:#132521;background:#f4f7f5}}
body{{margin:0}}main{{max-width:720px;margin:auto;padding:28px 20px 56px}}
a{{color:#155c48}}section,fieldset{{background:#fff;border:1px solid #cbdad3;border-radius:12px;padding:16px;margin:16px 0}}
h1{{font-size:1.8rem;margin:12px 0}}h2{{font-size:1.1rem}}label,small{{display:block;margin:8px 0}}
input:not([type=checkbox]),select,textarea{{font:inherit;max-width:100%;padding:8px;box-sizing:border-box;width:100%}}
button{{font:inherit;background:#155c48;border:0;border-radius:7px;color:white;padding:10px 16px;cursor:pointer}}
button:disabled{{opacity:.5}}video{{display:block;max-height:52vh;max-width:100%;background:#142621}}
</style><main><a href="/">대시보드</a> · <a href="/youtube-shorts">유튜브 비공개 업로드</a>
<h1>쇼츠 올리기</h1><div data-shorts-workspace>{body}</div><footer>{POLICY_LINKS}</footer></main>{controls_script(nonce)}</html>'''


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
        if key == "tiktok":
            if configs.get(key, {}).get("buffer"):
                username = escape(configs[key]["buffer"]["username"])
                checks.append(f'<label><input type="checkbox" name="target" value="tiktok"> TikTok 공개 게시 · @{username} (Buffer)</label>')
            elif configs.get(key, {}).get("direct"):
                checks.append('<small>현재 TikTok 테스트 연결은 비공개 계정에서만 사용할 수 있습니다.</small>')
                checks.append('<label><input type="checkbox" name="target" value="tiktok"> TikTok 직접 게시 · 테스트</label>')
            else:
                checks.append('<a href="/connections/oauth/tiktok-direct">TikTok 직접 게시 권한 연결</a>')
            continue
        if key in configs:
            checks.append(f'<label><input type="checkbox" name="target" value="{key}" checked> {label}</label>')
        else:
            checks.append(f'<label><input type="checkbox" disabled> {label} · 연결 필요</label>')
    notice = f'<p role="alert">{escape(message)}</p>' if message else ""
    tiktok = configs.get("tiktok", {})
    can_review = any(key in configs for key in PUBLIC_PLATFORMS) or tiktok.get("direct") or tiktok.get("buffer")
    disabled = "" if can_review else " disabled"
    buffer_label = "TikTok 공개 게시 연결 변경" if configs.get("tiktok", {}).get("buffer") else "TikTok 공개 게시 연결"
    buffer_setup = f'''<details><summary>{buffer_label}</summary>
<p>Buffer 무료 계정에 TikTok 채널을 연결하고 API 키를 발급하세요.</p>
<a href="https://publish.buffer.com/settings/channels" target="_blank" rel="noopener noreferrer">Buffer 채널 연결</a>
· <a href="https://publish.buffer.com/settings/api" target="_blank" rel="noopener noreferrer">API 키 발급</a>
<small>계정 조회, 게시물 읽기·쓰기, 미디어 업로드 권한을 선택하세요.</small>
<form action="/shorts-distribution/review" method="post" autocomplete="off">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<label>TikTok 사용자 이름 <input name="buffer_username" required placeholder="@사용자이름" value="{escape(tiktok.get("buffer", {}).get("username", ""))}"></label>
<label>Buffer API 키 <input type="password" name="buffer_key" required autocomplete="new-password" minlength="16" maxlength="1024"></label>
<label><input type="checkbox" name="buffer_confirm" value="yes" required> 이 계정을 TikTok 공개 게시에 연결합니다.</label>
<p role="alert"></p><button type="submit" name="mode" value="buffer_connect">연결 확인 및 저장</button></form></details>'''
    daily = (f'<details><summary>기존 1분뉴스 검토</summary>{_daily_news_card(daily_news, configs, csrf)}</details>'
             if daily_news else "")
    return f'''{notice}<form action="/shorts-distribution/review" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<label>영상 파일 (MP4) <input type="file" data-new-video accept=".mp4,video/mp4"></label>
<p data-video-status role="status"></p>
<details><summary>이미 등록한 영상 선택</summary>
<label>등록된 영상 <select name="asset">{"".join(items)}</select></label></details>
<label>제목 <input name="title" required maxlength="100"></label>
<label>첫 화면 제목 <input name="opening_title" maxlength="22" placeholder="제목을 입력하면 자동으로 채워집니다"></label>
<small>처음 1.8초에 크게 표시합니다. 영상에 제목이 있으면 비워 두세요.</small>
<label>소개글과 해시태그 <textarea name="caption" maxlength="{MAX_COMMON_CAPTION}" rows="4" aria-describedby="shorts-caption-help"></textarea></label>
<small id="shorts-caption-help">Threads는 {MAX_THREADS_CAPTION}자까지입니다. 더 긴 글은 검토 화면에서 Threads용으로 줄인 내용을 보여드립니다.
TikTok은 2,200자와 해시태그 5개까지 적용하며, 줄인 문구는 게시 전 검토할 수 있습니다.</small>
<fieldset><legend>게시할 채널</legend>{"".join(checks)}</fieldset>
<details><summary>예약 게시 (선택)</summary>
<label>게시 날짜와 시간 · 한국 시간 <input type="datetime-local" name="scheduled_local" step="60"></label>
<small>빈칸이면 즉시 게시합니다. 예약은 5분 이후부터 YouTube와 Buffer로 연결된 TikTok만 선택하세요.</small>
</details>
<details><summary>썸네일 추가 (선택)</summary>{_cover_input()}</details>
<p role="alert"></p><button type="submit" name="mode" value="public_selected"{disabled}>게시 전 검토</button>
<button type="submit" name="mode" value="check_receipts" formnovalidate>이 영상의 게시 기록 확인</button>
<p>다음 화면에서 영상과 채널을 확인한 뒤 게시를 승인합니다.</p>
<details><summary>이미 TikTok에 올린 영상 기록</summary>
<label>게시물 주소 <input type="url" name="manual_url" placeholder="https://www.tiktok.com/@계정/video/영상번호"></label>
<button type="submit" name="mode" value="tiktok_record">기존 영상 기록 검토</button>
<small>현재 선택한 MP4와 기존 게시물을 연결해 중복 전송을 막습니다.</small></details></form>{buffer_setup}{daily}'''


def _tiktok_controls(settings):
    options = "".join(f'<option value="{key}">{TIKTOK_PRIVACY[key]}</option>' for key in settings["privacy"])
    features = "".join(f'<label><input type="checkbox" name="tiktok_feature" value="{key}"> {TIKTOK_FEATURES[key]}</label>'
                       for key in settings["features"])
    return f'''<fieldset><legend>TikTok · {escape(settings["nickname"])} (@{escape(settings["username"])})</legend>
<label>공개 범위 <select name="tiktok_privacy" required><option value="">직접 선택하세요</option>{options}</select></label>
{features}
<label><input type="checkbox" name="tiktok_ai" value="yes"> AI 생성 콘텐츠 표시</label>
<label>홍보 콘텐츠 여부 <select name="tiktok_commercial" required>
<option value="">선택하세요</option><option value="no">홍보 콘텐츠 아님</option>
<option value="yes" disabled>홍보 콘텐츠는 TikTok 앱에서 게시하세요</option></select></label>
<label><input type="checkbox" name="tiktok_music" value="yes" required>
게시 시 TikTok <a href="https://www.tiktok.com/legal/page/global/music-usage-confirmation/en" target="_blank" rel="noopener">음악 사용 확인</a>에 동의합니다.</label>
<small>게시 후 TikTok에서 처리하는 데 시간이 걸릴 수 있습니다.</small></fieldset>'''


def confirmation(draft, ticket, csrf):
    public = draft.get("mode") in PUBLIC_MODES
    modes = {**MODES, "youtube": "새 영상 공개 업로드 또는 기존 영상 공개 전환"} if public else MODES
    if draft.get("mode") == "daily_public":
        modes["youtube"] = "검토 영상 공개 업로드"
    label = "일괄 공개 게시 승인" if public else "선택한 플랫폼 승인 및 전송"
    controls = ""
    if draft.get("tiktok_direct"):
        modes["tiktok"] = "직접 게시 · 선택한 공개 범위 적용"
        if draft["tiktok_direct"].get("buffer"):
            modes["tiktok"] = "Buffer를 통해 즉시 공개 게시 요청 · 영상과 소개글 전송"
        controls = _tiktok_controls(draft["tiktok_direct"])
        label = "선택한 채널 게시 승인"
    if draft.get("publish_at"):
        label = "예약 게시 승인"
        when = escape(draft["scheduled_local"].replace("T", " "))
        for key in draft["targets"]:
            modes[key] = f"{when} 한국 시간 · 공개 예약"
        if "tiktok" in draft["targets"]:
            modes["tiktok"] += " · Buffer로 영상과 소개글 전송"
    items = "".join(f'<li><b>{LABELS[key]}</b> · {escape(account["name"])}'
                    f'<small>{escape(modes[key])}</small></li>'
                    for key, account in draft["accounts"].items())
    url = f'/shorts-distribution/media/{quote(draft["asset_id"], safe="")}'
    if draft.get("manual_url"):
        label = "기존 TikTok 영상 기록 저장"
        controls = f'<p>기존 영상 <a href="{escape(draft["manual_url"])}" target="_blank" rel="noopener">TikTok에서 확인</a></p>'
    cover = ""
    if draft.get("cover_id"):
        cover_asset = draft.get("cover_asset_id", draft["asset_id"])
        cover_url = f'/shorts-distribution/cover/{quote(cover_asset, safe="")}/{quote(draft["cover_id"], safe="")}.jpg'
        cover = (f'<figure><img src="{cover_url}" alt="게시용 썸네일" width="180" '
                 'style="max-width:100%;max-height:320px;object-fit:contain"><figcaption>게시용 썸네일</figcaption></figure>'
                 '<p>선택한 YouTube·Instagram에 적용합니다. Threads는 영상 프레임을 사용하고 '
                 '게시 화면에서 최종 표지를 확인하세요.</p>')
    caption = escape(draft["caption"]).replace(chr(10), "<br>")
    if "threads_caption" in draft or "tiktok_caption" in draft:
        full_platforms = "·".join(LABELS[key] for key in draft["accounts"] if f"{key}_caption" not in draft)
        caption = f'<h3>{full_platforms} 소개글</h3><p>{caption}</p>' if full_platforms else ""
    else:
        caption = f'<p>{caption}</p>'
    if "threads_caption" in draft:
        threads_text = escape(draft["threads_caption"]).replace(chr(10), "<br>")
        caption += (f'<h3>Threads 소개글</h3>'
                    f'<p>글이 {MAX_THREADS_CAPTION}자를 넘어, Threads에는 아래 문구만 게시됩니다.</p>'
                    f'<p>{threads_text}</p>')
    if "tiktok_caption" in draft:
        tiktok_text = escape(draft["tiktok_caption"]).replace(chr(10), "<br>")
        caption += (f'<h3>TikTok 소개글</h3><p>2,200자 이내로 줄이고 해시태그는 앞에서 5개까지 사용합니다.</p>'
                    f'<p>{tiktok_text}</p>')
    opening = f'<p>첫 화면 제목 · {escape(draft["opening_title"])}</p>' if draft.get("opening_title") else ""
    return f'''<section><h2 tabindex="-1">{escape(draft["title"])}</h2>
<p>{escape(draft["filename"])}</p>{opening}<video controls preload="auto" src="{url}"></video>
{cover}{caption}<ul>{items}</ul></section>
<form action="/shorts-distribution/approve" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">
{controls}
<label><input type="checkbox" name="confirm" value="yes" required>
{"두 영상이 같은 것을 확인했습니다." if draft.get("manual_url") else "영상과 대상 계정, 공개 범위를 확인했으며 표시된 작업을 승인합니다."}</label>
<button type="submit">{label}</button> <a href="/shorts-distribution">다시 선택</a>
<p data-approval-status role="status"></p></form>'''


def _result_text(row):
    parts = [RESULT_LABELS.get(row["state"], "계정에서 결과 확인 필요")]
    if row.get("id"):
        parts.append(f'접수 ID {escape(str(row["id"]))}')
    if row.get("stage"):
        parts.append(f'단계 {escape(str(row["stage"]))}')
    if row.get("message"):
        parts.append(escape(row["message"]))
    if row.get("reason"):
        parts.append(f'오류 코드 {escape(str(row["reason"]))}')
        if row["reason"].split("/")[0] == "190":
            parts.append("Instagram 계정 재연결 필요")
    if row.get("cover") == "applied":
        parts.append("썸네일 전송 완료")
    if row.get("cover") == "processing":
        parts.append("YouTube 영상 처리 중 · 썸네일 대기")
    if row.get("cover") == "needs_check":
        parts.append("썸네일 적용 확인 필요")
    if row.get("cover") == "existing":
        parts.append("기존 게시물 표지 유지")
    return " · ".join(parts)


def receipt(results, *, ticket="", csrf="", filename=""):
    items = "".join(f'<li>{LABELS[key]} · {_result_text(row)}</li>' for key, row in results.items())
    youtube = results.get("youtube") or {}
    video_id = youtube.get("id")
    studio = (f'<p><a href="https://studio.youtube.com/video/{quote(str(video_id), safe="")}/edit" '
              'target="_blank" rel="noopener noreferrer">YouTube Studio에서 확인</a></p>' if video_id else "")
    retry = ""
    instagram = results.get("instagram") or {}
    if ticket and instagram.get("retryable"):
        action = "Instagram 기존 접수 이어서 게시" if instagram.get("resume") else "Instagram만 다시 게시"
        retry = f'''<form action="/shorts-distribution/approve" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">
<label><input type="checkbox" name="confirm" value="yes" required>
Instagram 릴스 목록에 이 영상이 없는 것을 확인했고, Instagram에만 다시 게시하는 데 동의합니다.</label>
<button type="submit" name="mode" value="retry_instagram">{action}</button>
<p data-approval-status role="status"></p></form>'''
    if ticket and video_id and youtube.get("cover") in {"processing", "needs_check"}:
        retry += f'''<form action="/shorts-distribution/approve" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">
<button type="submit" name="mode" value="retry_youtube_cover">YouTube 썸네일만 다시 적용</button>
<p data-approval-status role="status"></p></form>'''
    tiktok = results.get("tiktok") or {}
    status = ""
    if ticket and instagram.get("state") == "processing":
        status = f'''<form action="/shorts-distribution/approve" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">
<button type="submit" name="mode" value="check_instagram">Instagram 게시 상태 확인</button></form>'''
    if ticket and tiktok.get("direct") and tiktok.get("id") and tiktok["state"] in {"processing", "check_provider", "scheduled"}:
        status += f'''<form action="/shorts-distribution/approve" method="post">
<input type="hidden" name="_tak_csrf" value="{escape(csrf, quote=True)}">
<input type="hidden" name="ticket" value="{escape(ticket, quote=True)}">
<button type="submit" name="mode" value="check_tiktok_direct">TikTok 게시 상태 확인</button></form>'''
    link = tiktok.get("url")
    published = f'<p><a href="{escape(link)}" target="_blank" rel="noopener noreferrer">TikTok 영상 확인</a></p>' if link else ""
    source = f'<p>{escape(filename)} · 탁자동에 저장된 채널별 기록</p>' if filename else ""
    return (f'<section><h2 tabindex="-1">게시 결과</h2>{source}<ul>{items}</ul>{studio}{retry}{status}{published}</section>'
            '<a href="/shorts-distribution">다른 영상 검토</a>')
