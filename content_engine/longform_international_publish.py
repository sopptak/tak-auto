"""Channel-bound foreign longform publishing after the Korean source is public.

The dedicated credentials are encrypted separately from Korean/Shorts. A durable
per-language/episode claim is made before network upload; ambiguous uploads are
never retried automatically. Private MP4 bytes never leave the server except to
the intended YouTube channel. No private originals are deleted here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path

from .longform_dashboard import CHANNELS, PRODUCTION_CHANNELS, VIDEO_PREFIX
from .longform_international import InternationalStore, LANGS
from .longform_publish import EDIT_SCOPE, _store_args
from .postgres_document_store import DocumentStoreError
from .social_oauth import SocialOAuthError
from .youtube_publisher import YouTubeClient, YouTubeAPIError
from .youtube_shorts_workflow import YouTubeChannelVault, YouTubeWorkflowStore, verified_upload_channel

ACTIVE_LANGUAGES = tuple(code for code in CHANNELS if code != "ko")
PUBLISH_READY_LANGUAGES = tuple(code for code in PRODUCTION_CHANNELS if code != "ko")
UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
HASH = re.compile(r"[0-9a-f]{64}")
LABELS = {
    "uploading": "업로드 중 · 중복 방지",
    "upload_uncertain": "업로드 결과 불확실 · Studio 확인 필요",
    "private_processing": "YouTube 비공개 처리 중",
    "blocked": "게시 중단 · 확인 필요",
    "published": "게시 완료",
}
DESCRIPTION = {
    "ar": "النصف الثاني من الحياة - حكمة الحياة. سرد هادئ وأفكار عملية للحياة اليومية. الأمثلة خيالية.",
    "th": "ครึ่งหลังของชีวิต - ปัญญาในการดำเนินชีวิต การเล่าเรื่องอย่างสงบและแนวคิดที่นำไปใช้ได้จริงในชีวิตประจำวัน ตัวอย่างเป็นเรื่องสมมติ.",
    "ja": "人生の後半戦 - 生きる知恵。日々の暮らしに役立つ、静かな朗読。事例は架空のものです。",
    "en": "The Second Half of Life - Timeless Wisdom. A calm narration with practical ideas for everyday life. Examples are fictional.",
    "es": "La Segunda Mitad de la Vida - Sabiduría para Vivir. Una narración tranquila con ideas prácticas para la vida diaria. Los ejemplos son ficticios.",
    "hi": "जीवन का दूसरा अध्याय - जीवन की सीख। दैनिक जीवन के लिए शांत वाचन और व्यावहारिक विचार। उदाहरण काल्पनिक हैं।",
    "id": 'Paruh Kedua Kehidupan - Kebijaksanaan Hidup. Narasi tenang dan gagasan praktis untuk kehidupan sehari-hari. Contoh bersifat fiktif.',
    "pt": 'A Segunda Metade da Vida - Sabedoria para Viver. Uma narração tranquila com ideias práticas para o cotidiano. Os exemplos são fictícios.',
    "de": 'Die zweite Lebenshälfte - Lebensweisheit. Ruhige Erzählungen mit praktischen Gedanken für den Alltag. Die Beispiele sind fiktiv.',
    "bn": 'জীবনের দ্বিতীয় অধ্যায় - জীবনের প্রজ্ঞা. দৈনন্দিন জীবনের জন্য শান্ত বর্ণনা ও বাস্তব ভাবনা। উদাহরণগুলি কাল্পনিক।',
    "vi": 'Nửa Sau Cuộc Đời - Trí Tuệ Sống. Giọng kể nhẹ nhàng và những ý tưởng thiết thực cho cuộc sống. Các ví dụ là hư cấu.',
    "fr": 'La seconde moitié de la vie - Sagesse de vivre. Une narration paisible et des idées pratiques pour la vie quotidienne. Les exemples sont fictifs.',
    "ta": 'வாழ்க்கையின் இரண்டாம் பாதி - வாழ்வின் ஞானம். அன்றாட வாழ்க்கைக்கான அமைதியான உரையும் நடைமுறை சிந்தனைகளும். எடுத்துக்காட்டுகள் கற்பனையானவை.',
}
TAGS = {
    "ar": ["حكمة الحياة", "دروس الحياة", "النصف الثاني من الحياة"],
    "th": ["ปัญญาชีวิต", "บทเรียนชีวิต", "ครึ่งหลังของชีวิต"],
    "ja": ["人生の知恵", "人生の後半戦", "朗読"],
    "en": ["timeless wisdom", "life lessons", "second half of life"],
    "es": ["sabiduría de vida", "lecciones de vida", "bienestar"],
    "hi": ["जीवन की सीख", "जीवन का दूसरा अध्याय", "जीवन दर्शन"],
    "id": ['kebijaksanaan hidup', 'pelajaran hidup', 'paruh kedua kehidupan'],
    "pt": ['sabedoria de vida', 'lições de vida', 'segunda metade da vida'],
    "de": ['Lebensweisheit', 'Lebenslektionen', 'zweite Lebenshälfte'],
    "bn": ['জীবনের প্রজ্ঞা', 'জীবনের শিক্ষা', 'জীবনের দ্বিতীয় অধ্যায়'],
    "vi": ['trí tuệ sống', 'bài học cuộc sống', 'nửa sau cuộc đời'],
    "fr": ['sagesse de vivre', 'leçons de vie', 'seconde moitié de la vie'],
    "ta": ['வாழ்வின் ஞானம்', 'வாழ்க்கைப் பாடங்கள்', 'வாழ்க்கையின் இரண்டாம் பாதி'],
}


def target(language):
    if language not in ACTIVE_LANGUAGES:
        raise ValueError("지원하지 않는 외국어 채널입니다.")
    return CHANNELS[language][1]


def _key(label):
    return "upload:" + hashlib.sha256(("tak-longform-intl:" + label).encode("utf-8")).hexdigest()


def job_key(language, episode):
    target(language)
    return _key(f"publish:{language}:{episode}")


class InternationalConnectionStore(YouTubeWorkflowStore):
    def __init__(self, dsn, *, language, ssl_root_cert="system"):
        super().__init__(dsn, ssl_root_cert=ssl_root_cert)
        self.key = _key("oauth:" + language)
        target(language)

    def read_connection(self):
        row = self._read_state(self.key)
        return row.get("encrypted") if isinstance(row, dict) else None

    def write_connection(self, encrypted):
        with self._connection() as conn:
            conn.execute("""INSERT INTO tak_auto_private.youtube_shorts_state(key,payload)
                VALUES (%s,jsonb_build_object('encrypted',%s::text))
                ON CONFLICT(key) DO UPDATE SET payload=EXCLUDED.payload,updated_at=now()""",
                (self.key, encrypted))


def vault(language):
    target(language)
    dsn, cert = _store_args()
    return YouTubeChannelVault(InternationalConnectionStore(dsn, language=language, ssl_root_cert=cert),
                               os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))


def save_connection(language, result):
    """The OAuth callback is channel-bound; mismatched grants are never saved."""
    if result["profile"].get("account_id") != target(language):
        raise SocialOAuthError("선택한 외국어 전용 채널과 실제 YouTube 채널이 다릅니다. 연결을 저장하지 않았습니다.")
    scopes = str(result.get("scopes", "")).replace(",", " ").split()
    if not {UPLOAD_SCOPE, EDIT_SCOPE}.issubset(scopes):
        raise SocialOAuthError("업로드 및 공개 게시 권한을 함께 승인해 주세요.")
    vault(language).save("youtube_shorts", result["tokens"], result["profile"], scopes=" ".join(scopes))


def channel(language):
    expected = target(language)
    item = verified_upload_channel(vault(language))
    if (item.get("account_id") != expected or
            EDIT_SCOPE not in str(item.get("granted_scopes", "")).replace(",", " ").split()):
        raise ValueError("해당 외국어 전용 채널의 게시 권한을 연결하세요.")
    return item


def connected(language):
    try:
        channel(language)
        return True
    except (ValueError, KeyError, SocialOAuthError, DocumentStoreError, OSError):
        return False


def client(language):
    item = channel(language)
    c = YouTubeClient(os.environ["YOUTUBE_OAUTH_CLIENT_ID"].strip(),
                      os.environ["YOUTUBE_OAUTH_CLIENT_SECRET"].strip(), item["refresh_token"],
                      required_refresh_scopes=frozenset({UPLOAD_SCOPE, EDIT_SCOPE}))
    return c


def approved_parent(records, episode, revision):
    # Require Korean publication, not merely an unconfirmed approval; ensures
    # the exact version was approved AND publicly posted before any foreign write.
    return isinstance(records, list) and any(
        isinstance(r, dict) and r.get("episode") == episode and r.get("revision") == revision
        and r.get("status") == "published" and r.get("published_url")
        and (episode <= 3 or (r.get("publish_state") == "published"
             and r.get("publish_channel_id") == CHANNELS["ko"][1]))
        and str(r["published_url"]).startswith(VIDEO_PREFIX)
        and VIDEO_ID.fullmatch(str(r["published_url"])[len(VIDEO_PREFIX):])
        for r in records)


def validate(item):
    language = item["language"]
    target(language)
    if language not in PUBLISH_READY_LANGUAGES:
        raise ValueError("신규 언어는 아직 영상 제작 검증 중입니다.")
    voice, minimum, maximum, cap = LANGS[language]
    if (type(item["episode"]) is not int or not 1 <= item["episode"] <= 100000 or
            type(item["revision"]) is not int or item["revision"] < 1 or
            not 1 <= len(item["title"].strip()) <= 100 or any(c in item["title"] for c in "<>") or
            not minimum <= item["duration"] <= maximum or
            not 12 <= item["size"] <= cap or item["voice"] != voice or
            not HASH.fullmatch(item["sha256"] or "")):
        raise ValueError("외국어 영상의 제목, 길이, 음성, 크기 또는 해시가 유효하지 않습니다.")


def description(item):
    lang = item["language"]
    return (DESCRIPTION[lang] + "\n\n" + (item["chapters"] or "").strip()).strip()


class PublishStore(InternationalStore):
    def candidates(self):
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '15s'")
            rows = conn.execute("""SELECT i.language,i.episode,i.revision,i.title,i.duration_seconds,
                octet_length(i.video),i.sha256,i.voice,i.chapters,i.youtube_video_id
                FROM tak_auto_private.longform_international i
                WHERE i.language = ANY(%s) AND i.status='review_ready' AND i.video IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM tak_auto_private.longform_international p
                    WHERE p.language=i.language AND p.episode=i.episode AND p.status='published')
                  AND EXISTS (SELECT 1 FROM tak_auto_private.content_documents d
                    CROSS JOIN LATERAL jsonb_array_elements(d.payload) e
                    WHERE d.key='longform_review' AND e->>'episode'=i.episode::text
                    AND e->>'revision'=i.revision::text AND e->>'status'='published')
                ORDER BY i.episode,i.language,i.revision DESC""", (list(PUBLISH_READY_LANGUAGES),)).fetchall()
        names = ("language","episode","revision","title","duration","size","sha256","voice","chapters","video_id")
        return [dict(zip(names, r)) for r in rows]

    def state(self, item):
        with self._connection() as conn:
            row = conn.execute("SELECT payload FROM tak_auto_private.youtube_shorts_state WHERE key=%s",
                (job_key(item["language"], item["episode"]),)).fetchone()
        return row[0] if row else None

    def eligible(self, item):
        with self._connection() as conn:
            parent = conn.execute("SELECT payload FROM tak_auto_private.content_documents WHERE key='longform_review'").fetchone()
            row = conn.execute("""SELECT 1 FROM tak_auto_private.longform_international
                WHERE language=%s AND episode=%s AND revision=%s AND sha256=%s AND status='review_ready' AND video IS NOT NULL""",
                (item["language"], item["episode"], item["revision"], item["sha256"])).fetchone()
        return bool(parent and row and approved_parent(parent[0], item["episode"], item["revision"]))

    def claim(self, item):
        lang, ep, rev = item["language"], item["episode"], item["revision"]
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '15s'")
            # Parent lock matches Korean approval and render writes. Lock order
            # parent -> international -> claim prevents two workers uploading.
            parent = conn.execute("SELECT payload FROM tak_auto_private.content_documents WHERE key='longform_review' FOR UPDATE").fetchone()
            if not parent or not approved_parent(parent[0], ep, rev):
                return False
            row = conn.execute("""SELECT sha256,youtube_video_id FROM tak_auto_private.longform_international
                WHERE language=%s AND episode=%s AND revision=%s AND status='review_ready' AND video IS NOT NULL
                FOR UPDATE""", (lang, ep, rev)).fetchone()
            if not row or row[0] != item["sha256"] or row[1]:
                return False
            if conn.execute("""SELECT 1 FROM tak_auto_private.longform_international
                WHERE language=%s AND episode=%s AND (status='published' OR youtube_video_id IS NOT NULL)""", (lang, ep)).fetchone():
                return False
            payload = {"status":"uploading","revision":rev,"sha256":item["sha256"],"channel_id":target(lang)}
            claimed = conn.execute("""INSERT INTO tak_auto_private.youtube_shorts_state(key,payload)
                VALUES (%s,%s::jsonb) ON CONFLICT(key) DO NOTHING RETURNING key""",
                (job_key(lang, ep), json.dumps(payload))).fetchone()
            return bool(claimed)

    def record_id(self, item, video_id):
        if not VIDEO_ID.fullmatch(video_id):
            raise ValueError("Invalid YouTube ID")
        lang, ep, rev = item["language"], item["episode"], item["revision"]
        with self._connection() as conn:
            # Both writes are in one transaction. If either fails, never retry upload.
            row = conn.execute("""UPDATE tak_auto_private.longform_international
                SET youtube_video_id=%s,updated_at=now()
                WHERE language=%s AND episode=%s AND revision=%s AND sha256=%s
                AND status='review_ready' AND youtube_video_id IS NULL RETURNING episode""",
                (video_id,lang,ep,rev,item["sha256"])).fetchone()
            if not row:
                raise ValueError("Foreign publication row changed")
            changed = conn.execute("""UPDATE tak_auto_private.youtube_shorts_state
                SET payload=payload||jsonb_build_object('status','private_processing','video_id',%s::text),updated_at=now()
                WHERE key=%s AND payload->>'status'='uploading' AND payload->>'revision'=%s
                  AND payload->>'sha256'=%s AND payload->>'channel_id'=%s RETURNING key""",
                (video_id,job_key(lang,ep),str(rev),item["sha256"],target(lang))).fetchone()
            if not changed:
                raise ValueError("Foreign publication claim changed")

    def flag(self, item, expected, status):
        with self._connection() as conn:
            conn.execute("""UPDATE tak_auto_private.youtube_shorts_state
                SET payload=payload||jsonb_build_object('status',%s::text),updated_at=now()
                WHERE key=%s AND payload->>'status'=%s AND payload->>'revision'=%s
                    AND payload->>'sha256'=%s AND payload->>'channel_id'=%s""",
                (status,job_key(item["language"],item["episode"]),expected,str(item["revision"]),
                 item["sha256"],target(item["language"])))

    def finish(self, item, video_id):
        lang, ep, rev = item["language"], item["episode"], item["revision"]
        with self._connection() as conn:
            parent = conn.execute("SELECT payload FROM tak_auto_private.content_documents WHERE key='longform_review' FOR UPDATE").fetchone()
            if not parent or not approved_parent(parent[0], ep, rev):
                return False
            row = conn.execute("""UPDATE tak_auto_private.longform_international
                SET status='published',published_url=%s,published_at=now(),updated_at=now(),
                    video=CASE WHEN episode>=4 THEN NULL ELSE video END
                WHERE language=%s AND episode=%s AND revision=%s AND sha256=%s AND status='review_ready'
                  AND youtube_video_id=%s RETURNING episode""",
                (VIDEO_PREFIX+video_id,lang,ep,rev,item["sha256"],video_id)).fetchone()
            if not row:
                return False
            changed = conn.execute("""UPDATE tak_auto_private.youtube_shorts_state
                SET payload=payload||jsonb_build_object('status','published'),updated_at=now()
                WHERE key=%s AND payload->>'status'='private_processing' AND payload->>'video_id'=%s
                    AND payload->>'revision'=%s AND payload->>'sha256'=%s AND payload->>'channel_id'=%s RETURNING key""",
                (job_key(lang,ep),video_id,str(rev),item["sha256"],target(lang))).fetchone()
            if not changed:
                raise ValueError("Foreign publication claim changed")
            return True


def store():
    dsn, cert = _store_args()
    return PublishStore(dsn, ssl_root_cert=cert)


def _state_matches(state, item):
    return (isinstance(state, dict) and state.get("revision") == item["revision"]
            and state.get("sha256") == item["sha256"]
            and state.get("channel_id") == target(item["language"]))


def _write_mp4(db, item, path):
    digest = hashlib.sha256()
    with path.open("wb") as f:
        for offset in range(0, item["size"], 1024 * 1024):
            length = min(1024 * 1024, item["size"] - offset)
            chunk = db.read_range(item["language"], item["episode"], item["revision"], offset, length)
            if not chunk or len(chunk) != length or (offset == 0 and chunk[4:8] != b"ftyp"):
                raise ValueError("Invalid or incomplete MP4")
            f.write(chunk)
            digest.update(chunk)
    if digest.hexdigest() != item["sha256"]:
        raise ValueError("MP4 digest mismatch")


def _job(db, item, build_client=client, report=lambda stage: None):
    report('validation')
    validate(item)
    report('parent_eligibility')
    if not db.eligible(item):
        report('parent_not_eligible')
        return
    lang = item["language"]
    report('existing_claim')
    state = db.state(item)
    if state and (not _state_matches(state, item) or state.get("status") != "private_processing"):
        return  # durable claim, uncertain upload, or any other non-retryable state
    if not state and item.get("video_id"):
        return  # untracked existing YouTube ID: never upload another copy
    report('channel_identity')
    c = build_client(lang)
    # Verify actual selected channel at use time even if an injected client is provided.
    if c.get_channel_profile().channel_id != target(lang):
        raise ValueError("Unexpected destination channel")
    report("channel_verified")
    if not state:
        body = description(item)
        if len(body.encode("utf-8")) > 5000 or any(x in body for x in "<>"):
            raise ValueError("Invalid description")
        with tempfile.TemporaryDirectory(prefix="tak-intl-publish-") as d:
            path = Path(d) / "approved.mp4"
            report('verify_mp4')
            _write_mp4(db, item, path)
            report('claim')
            if not db.claim(item):
                report('claim_not_granted')
                return
            try:
                report('upload_private')
                result = c.upload_short(path, title=item["title"], description=body,
                    privacy_status="private", category_id="27", tags=TAGS[lang])
                video_id = result.video_id
                report('record_video_id')
                db.record_id(item, video_id)
            except (ValueError, OSError, YouTubeAPIError, DocumentStoreError):
                # The upload may have reached YouTube. Never automatically retry.
                report('upload_uncertain')
                db.flag(item, "uploading", "upload_uncertain")
                return
    else:
        video_id = state.get("video_id", "")
        if not VIDEO_ID.fullmatch(video_id) or item.get("video_id") != video_id:
            return
    report('check_processing')
    st = c.get_video_status(video_id)
    if not st.found:
        return
    if st.upload_status in {"failed","rejected","deleted"} or st.processing_status in {"failed","terminated"}:
        db.flag(item,"private_processing","blocked")
        return
    if not (st.processing_status == "succeeded" or st.upload_status == "processed"):
        return
    if not db.eligible(item):
        return
    # make_video_public checks the exact video's snippet.channelId even when
    # already public; never trust a public flag alone. Auto-generated frame is
    # used rather than forcing a custom thumbnail on unverified channels.
    report('make_public')
    c.make_video_public(video_id, target(lang))
    st = c.get_video_status(video_id)
    if st.found and st.privacy_status == "public":
        report('record_publication')
        db.finish(item, video_id)


def publication_status(rows):
    result = {}
    try:
        db = store()
        for r in rows:
            if r["language"] in ACTIVE_LANGUAGES and r["status"] == "review_ready":
                state = db.state(r)
                if isinstance(state, dict):
                    result[(r["language"], r["episode"])] = LABELS.get(state.get("status"), "게시 확인 필요")
    except (DocumentStoreError, ValueError, OSError):
        pass
    return result


def start_worker(stop):
    def run():
        print("Foreign longform worker started", flush=True)
        while not stop.is_set():
            try:
                db = store()
                for item in db.candidates():
                    if stop.is_set():
                        break
                    language, episode = item["language"], item["episode"]
                    stage = "connection"
                    def report(value):
                        nonlocal stage
                        stage = value
                        print(f"Foreign longform {language} ep{episode}: {stage}", flush=True)
                    try:
                        if connected(language):
                            _job(db, item, report=report)
                        else:
                            report("connection_unavailable")
                    except (DocumentStoreError, ValueError, KeyError, SocialOAuthError, YouTubeAPIError, OSError) as error:
                        # Log only safe metadata and exception class, never exception text.
                        print(f"Foreign longform {language} ep{episode}: {stage} failed ({type(error).__name__})", flush=True)
                        continue
            except (DocumentStoreError, ValueError, OSError) as error:
                print(f"Foreign longform candidate scan failed ({type(error).__name__})", flush=True)
            stop.wait(45)
    thread = threading.Thread(target=run, name="longform-international-publisher", daemon=True)
    thread.start()
    return thread
