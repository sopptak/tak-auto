"""Approved-only, channel-bound, durable longform YouTube publication."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import tempfile
import threading
from pathlib import Path

from . import longform_review
from .longform_media import LongformMediaStore, MAX_VIDEO, PUBLIC_URL
from .postgres_document_store import DocumentStoreError
from .social_oauth import SocialOAuthError
from .youtube_publisher import YouTubeClient, YouTubeAPIError
from .youtube_shorts_workflow import YouTubeWorkflowStore, YouTubeChannelVault, verified_upload_channel

CHANNEL_ID = "UCkiolKmHO1q-jhuq4YNhdCg"
CHANNEL_NAME = "인생의 후반전 - 삶의 지혜"
EDIT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
_ACTIVE = {"queued", "waiting_connection", "waiting_thumbnail", "uploading", "private_processing", "publish_check"}
_BLOCKED = {"upload_uncertain", "blocked"}
_LABELS = {"queued": "자동 게시 대기", "waiting_connection": "롱폼 채널 연결 대기",
           "waiting_thumbnail": "검수 썸네일 파일 준비 대기", "uploading": "업로드 중 · 중복 전송 금지",
           "private_processing": "유튜브 비공개 처리 중", "publish_check": "공개 상태 확인 중",
           "upload_uncertain": "업로드 결과 불확실 · 중복 방지로 중단", "blocked": "게시 확인 필요",
           "published": "공개 게시 완료"}


def _key(name):
    return "upload:" + hashlib.sha256(("tak-longform:" + name).encode()).hexdigest()


def thumbnail_key(episode, revision):
    return _key(f"thumbnail:{episode}:{revision}")


class LongformConnectionStore(YouTubeWorkflowStore):
    """Separate encrypted connection; never replace the existing Shorts grant."""

    def read_connection(self):
        row = self._read_state(_key("oauth-connection"))
        return row.get("encrypted") if isinstance(row, dict) else None

    def write_connection(self, encrypted):
        with self._connection() as conn:
            conn.execute("""INSERT INTO tak_auto_private.youtube_shorts_state(key,payload)
                          VALUES (%s,jsonb_build_object('encrypted',%s::text))
                          ON CONFLICT(key) DO UPDATE SET payload=EXCLUDED.payload,updated_at=now()""",
                         (_key("oauth-connection"), encrypted))


def _store_args():
    return (os.getenv("TAK_AUTO_DATA_DSN") or os.getenv("TAK_AUTO_QUEUE_DSN", ""),
            os.getenv("TAK_AUTO_DATA_SSL_ROOT_CERT") or os.getenv("TAK_AUTO_QUEUE_SSL_ROOT_CERT") or "system")


def vault():
    dsn, cert = _store_args()
    return YouTubeChannelVault(LongformConnectionStore(dsn, ssl_root_cert=cert),
                               os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))


def channel():
    item = verified_upload_channel(vault())
    if item.get("account_id") != CHANNEL_ID or EDIT_SCOPE not in str(item.get("granted_scopes","")).split():
        raise ValueError("롱폼 전용 채널 공개 게시 권한을 연결하세요.")
    return item


def connected():
    try:
        channel()
        return True
    except (ValueError, SocialOAuthError, DocumentStoreError):
        return False


def client():
    item = channel()
    c = YouTubeClient(os.environ["YOUTUBE_OAUTH_CLIENT_ID"].strip(),
                      os.environ["YOUTUBE_OAUTH_CLIENT_SECRET"].strip(), item["refresh_token"])
    if c.get_channel_profile().channel_id != CHANNEL_ID:
        raise ValueError("롱폼 전용 채널 ID가 일치하지 않습니다.")
    return c


def label(state):
    return _LABELS.get(state, "검수 승인 · 아직 게시 요청 없음")


def locked(item):
    return item.get("publish_state") in _ACTIVE | _BLOCKED


def validate_record(item):
    if (not 1800 <= item["duration_seconds"] <= 3600 or
            item["video_url"] != f"{PUBLIC_URL}/longform-review/video/{item['episode']}/{item['revision']}" or
            not item.get("thumbnail_url")):
        raise ValueError("최신 검수 영상/썸네일/길이를 확인하세요.")
    if not 0 < len(item["title"]) <= 100:
        raise ValueError("YouTube 제목은 100자 이하여야 합니다.")
    desc = description(item)
    if len(desc.encode("utf-8")) > 5000:
        raise ValueError("게시 설명과 챕터가 YouTube 5000바이트 제한을 초과했습니다.")


def description(item):
    body = item.get("description", "").strip()
    chapters = item.get("chapters", "").strip()
    return body if not chapters or chapters in body else "\n\n".join(filter(None, (body, chapters)))


def tags(item):
    result = []
    for value in re.split(r"[,#\n]+", item.get("keywords", "")):
        value = value.strip()
        if value and len(value) <= 70 and sum(len(t)+1 for t in result)+len(value)+1 <= 400:
            result.append(value)
    return result


def approve(records, episode, revision, note):
    """Called only by authenticated, CSRF-checked explicit 'approve & public' POST."""
    item = next((r for r in records if r["episode"] == episode and r["revision"] == revision), None)
    if not item or item["status"] == "published" or locked(item):
        raise ValueError("이미 게시 요청했거나 최신 회차가 아닙니다.")
    validate_record(item)
    updated = longform_review.review(records, episode, revision, "approved", note)
    target = next(r for r in updated if r["episode"] == episode)
    target["publish_state"] = "queued"
    target["publish_channel_id"] = CHANNEL_ID
    target["history"].append({"at": longform_review._now(), "status": "approved", "note": "검수 승인 · 롱폼 채널 공개 게시 요청"})
    return updated


class LongformPublishStore(LongformMediaStore):
    def mutate(self, transform):
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '15s'")
            row = conn.execute("SELECT payload FROM tak_auto_private.content_documents WHERE key='longform_review' FOR UPDATE").fetchone()
            records = row[0] if row else []
            error = None
            try:
                updated = transform(records)
            except ValueError as exc:
                error = exc
                updated = None
            if updated is not None:
                conn.execute("""INSERT INTO tak_auto_private.content_documents(key,payload)
                             VALUES ('longform_review',%s::jsonb) ON CONFLICT(key) DO UPDATE
                             SET payload=EXCLUDED.payload,updated_at=now()""",
                             (json.dumps(updated, ensure_ascii=False),))
        if error is not None:
            raise error
        return updated

    def change(self, episode, revision, expected, state, **fields):
        def transform(rows):
            item = next((r for r in rows if r["episode"] == episode and r["revision"] == revision), None)
            if (not item or item["status"] != "approved" or item.get("publish_channel_id") != CHANNEL_ID
                    or item.get("publish_state") not in expected):
                return None
            item.update(publish_state=state, **fields)
            if state == "published":
                item["status"] = "published"
                item["published_url"] = "https://www.youtube.com/watch?v=" + item["youtube_video_id"]
                item["history"] = [*item.get("history", []), {"at": longform_review._now(),
                    "status":"published", "note":"YouTube 공개 상태 및 채널 확인 완료"}]
            return rows
        return self.mutate(transform) is not None

    def thumbnail(self, item):
        with self._connection() as conn:
            row = conn.execute("SELECT payload FROM tak_auto_private.youtube_shorts_state WHERE key=%s",
                               (thumbnail_key(item["episode"], item["revision"]),)).fetchone()
        if not row:
            return None
        data = row[0]
        if not isinstance(data, dict) or data.get("source_url") != item["thumbnail_url"]:
            return None
        try:
            raw = base64.b64decode(data["image_b64"], validate=True)
            if len(raw) > 2 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != data["sha256"]:
                return None
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as img:
                if img.width * img.height > 12_000_000 or img.width < 640:
                    return None
                out = io.BytesIO()
                img.convert("RGB").save(out, format="JPEG", quality=90, optimize=True)
                jpeg = out.getvalue()
            return jpeg if len(jpeg) <= 2 * 1024 * 1024 else None
        except (ValueError, KeyError, OSError):
            return None


def store():
    dsn, cert = _store_args()
    if os.getenv("TAK_AUTO_DATA_BACKEND", "").lower() != "postgres":
        raise DocumentStoreError("롱폼 자동 게시에는 비공개 DB가 필요합니다.")
    return LongformPublishStore(dsn, ssl_root_cert=cert)


def _job(store, item, build_client=client):
    ep, rev, state = item["episode"], item["revision"], item["publish_state"]
    if item.get("publish_channel_id") != CHANNEL_ID or item["status"] != "approved":
        return
    initial = {"queued","waiting_connection","waiting_thumbnail"}
    known = {"private_processing","publish_check"}
    if state not in initial | known:
        return
    try:
        validate_record(item)
        c = build_client()
    except (ValueError, KeyError, SocialOAuthError, DocumentStoreError, YouTubeAPIError, OSError):
        if state in initial:
            store.change(ep, rev, initial, "waiting_connection")
        return
    thumb = store.thumbnail(item)
    if not thumb:
        if state in initial:
            store.change(ep, rev, initial, "waiting_thumbnail")
        return
    video_id = item.get("youtube_video_id", "")
    if state in initial:
        size = store.size(ep, rev)
        if not size or not 12 <= size <= MAX_VIDEO:
            store.change(ep, rev, initial, "blocked", publish_error="검수 영상이 없거나 저장 크기가 올바르지 않습니다.")
            return
        with tempfile.TemporaryDirectory(prefix="tak-longform-") as d:
            path = Path(d) / "approved.mp4"
            with path.open("wb") as f:
                for offset in range(0, size, 1024 * 1024):
                    length = min(1024 * 1024, size - offset)
                    chunk = store.read_range(ep, rev, offset, length)
                    if not chunk or len(chunk) != length:
                        return
                    if offset == 0 and chunk[4:8] != b"ftyp":
                        store.change(ep, rev, initial, "blocked", publish_error="MP4 형식 오류")
                        return
                    f.write(chunk)
            # The claim survives restarts; never retry an upload without a confirmed ID.
            if not store.change(ep, rev, initial, "uploading"):
                return
            try:
                result = c.upload_short(path, title=item["title"], description=description(item),
                                        privacy_status="private", category_id="27", tags=tags(item))
                video_id = result.video_id
                if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                    raise ValueError("Invalid YouTube ID")
            except (ValueError, OSError, YouTubeAPIError):
                store.change(ep, rev, {"uploading"}, "upload_uncertain",
                             publish_error="업로드 결과를 확인할 수 없어 중복 게시 방지를 위해 중단했습니다.")
                return
            if not store.change(ep, rev, {"uploading"}, "private_processing", youtube_video_id=video_id):
                return
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return
    try:
        st = c.get_video_status(video_id)
        if not st.found:
            return
        if st.upload_status in {"failed","rejected","deleted"} or st.processing_status in {"failed","terminated"}:
            store.change(ep, rev, known, "blocked", publish_error="유튜브 영상 처리 실패·거부. Studio에서 확인하세요.")
            return
        if st.processing_status != "succeeded" and st.upload_status != "processed":
            return
        if st.privacy_status != "public":
            c.set_thumbnail(video_id, thumb)
            store.change(ep, rev, known, "publish_check")
            c.make_video_public(video_id, CHANNEL_ID)
            st = c.get_video_status(video_id)
        if st.found and st.privacy_status == "public":
            # make_video_public verifies the channel for the exact existing ID; it is idempotent.
            c.make_video_public(video_id, CHANNEL_ID)
            store.change(ep, rev, known, "published", youtube_video_id=video_id)
    except (ValueError, OSError, YouTubeAPIError):
        # Never create another video. The private ID is retained for subsequent checks.
        return


def start_worker(stop):
    def run():
        while not stop.is_set():
            try:
                db = store()
                rows = db.read("longform_review", [])
                for r in rows:
                    if stop.is_set():
                        break
                    if r["episode"] > 3:
                        continue
                    if r.get("publish_state") in {"queued","waiting_connection","waiting_thumbnail","private_processing","publish_check"}:
                        _job(db, r)
            except (DocumentStoreError, OSError, ValueError, KeyError, SocialOAuthError, YouTubeAPIError):
                pass
            stop.wait(45)
    thread = threading.Thread(target=run, name="longform-approved-publisher", daemon=True)
    thread.start()
    return thread
