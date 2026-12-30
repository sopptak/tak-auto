"""Private, explicitly approved YouTube uploads and persistent channel connections."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from .postgres_document_store import DocumentStoreError, PostgresDocumentStore
from .social_oauth import OAuthTokenVault, SocialOAuthError
from .youtube_publisher import YouTubeClient

MAX_VIDEO_BYTES = 100 * 1024 * 1024
UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
SHORTS_BLOG_URL = "https://blog.naver.com/tmong2"
SHORTS_BLOG_FOOTER = f"탁지점장 네이버 블로그 · {SHORTS_BLOG_URL}"


def shorts_description_with_blog(description: str) -> str:
    lines = [line for line in description.splitlines() if line.strip() not in {SHORTS_BLOG_FOOTER, SHORTS_BLOG_URL}]
    body = "\n".join(lines).strip()
    return "\n\n".join(filter(None, (body, SHORTS_BLOG_FOOTER)))


class YouTubeWorkflowStore(PostgresDocumentStore):
    @staticmethod
    def _upload_db_key(key):
        if re.fullmatch(r"upload:[0-9a-f]{64}", key):
            return key
        return "upload:" + hashlib.sha256(key.encode("utf-8")).hexdigest()

    def _read_state(self, key):
        with self._connection() as connection:
            row = connection.execute(
                "select payload from tak_auto_private.youtube_shorts_state where key = %s", (key,),
            ).fetchone()
        return row[0] if row else None

    def read_connection(self):
        return self._read_state("connection")

    def write_connection(self, encrypted: str):
        with self._connection() as connection:
            connection.execute(
                """insert into tak_auto_private.youtube_shorts_state (key, payload)
                   values ('connection', to_jsonb(%s::text))
                   on conflict (key) do update set payload = excluded.payload, updated_at = now()""",
                (encrypted,),
            )

    def claim_upload(self, key: str):
        key = self._upload_db_key(key)
        with self._connection() as connection:
            claimed = connection.execute(
                """insert into tak_auto_private.youtube_shorts_state (key, payload)
                   values (%s, '{"status":"uploading"}'::jsonb)
                   on conflict (key) do nothing returning key""", (key,),
            ).fetchone()
            if claimed:
                return None
            return connection.execute(
                "select payload from tak_auto_private.youtube_shorts_state where key = %s", (key,),
            ).fetchone()[0]

    def read_upload(self, key: str):
        return self._read_state(self._upload_db_key(key))

    def claim_instagram_retry(self, key: str) -> dict | None:
        """Reserve an explicit retry of a stale legacy claim or a pre-publication failure."""
        with self._connection() as connection:
            row = connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = jsonb_build_object('status', 'uploading', 'instagram_retry', true) ||
                       jsonb_strip_nulls(jsonb_build_object('instagram_container', payload->>'instagram_container')),
                       updated_at = now()
                   where key = %s and payload->>'status' = 'uploading'
                     and not (payload ? 'video_id' or payload ? 'request_id')
                     and ((payload = '{"status":"uploading"}'::jsonb and updated_at < now() - interval '10 minutes')
                          or (payload ? 'instagram_container' and payload - 'instagram_container' = '{"status":"uploading"}'::jsonb
                              and updated_at < now() - interval '10 minutes')
                          or payload->>'instagram_retryable' = 'true')
                   returning payload""", (self._upload_db_key(key),),
            ).fetchone()
        return row[0] if row else None

    def record_instagram_container(self, key: str, container_id: str, account_id: str):
        """Persist the approved account and container before handing off to the worker."""
        if not re.fullmatch(r"[0-9]+", container_id):
            raise ValueError("Instagram 릴스 접수 ID가 올바르지 않습니다.")
        with self._connection() as connection:
            row = connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload || jsonb_build_object(
                       'instagram_container', %s::text, 'instagram_account', %s::text,
                       'instagram_next_check', now(), 'instagram_checks', 0,
                       'instagram_stage', '영상 처리', 'instagram_retryable', false), updated_at = now()
                   where key = %s and payload->>'status' = 'uploading'
                     and not (payload ? 'instagram_next_check' or payload ? 'video_id')
                     and (not (payload ? 'instagram_container') or
                          (payload->>'instagram_container' = %s and payload->>'instagram_retry' = 'true'))
                   returning key""", (container_id, account_id, self._upload_db_key(key), container_id),
            ).fetchone()
            if not row:
                raise ValueError("Instagram 접수 기록을 저장할 수 없습니다.")

    def claim_due_instagram(self):
        """Reserve one status check for a minute, including across overlapping deployments."""
        with self._connection() as connection:
            return connection.execute(
                """with due as (
                       select key from tak_auto_private.youtube_shorts_state
                       where payload->>'status' = 'uploading' and payload ? 'instagram_account'
                         and payload ? 'instagram_container' and payload ? 'instagram_next_check'
                         and (payload->>'instagram_next_check')::timestamptz <= now()
                       order by payload->>'instagram_next_check'
                       limit 1 for update skip locked
                   )
                   update tak_auto_private.youtube_shorts_state as state
                   set payload = state.payload || jsonb_build_object(
                       'instagram_next_check', now() + interval '1 minute',
                       'instagram_checks', (state.payload->>'instagram_checks')::int + 1),
                       updated_at = now()
                   from due where state.key = due.key
                   returning state.key, state.payload""",
            ).fetchone()

    def claim_instagram_publish(self, key, container_id, check):
        """Commit the final POST intent first. After a crash only read-only checks are safe."""
        with self._connection() as connection:
            row = connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload || jsonb_build_object('instagram_stage', '최종 게시',
                       'instagram_next_check', now() + interval '1 minute'), updated_at = now()
                   where key = %s and payload->>'status' = 'uploading'
                     and payload->>'instagram_container' = %s and payload->>'instagram_stage' = '영상 처리'
                     and payload->>'instagram_checks' = %s and payload ? 'instagram_next_check'
                   returning key""", (key, container_id, str(check)),
            ).fetchone()
        return bool(row)

    def record_instagram_error(self, key: str, stage: str, code: str, retryable: bool, *, check=None):
        with self._connection() as connection:
            connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = (case when %s then payload - 'instagram_container' else payload end)
                       - 'instagram_next_check'
                       || jsonb_build_object('instagram_stage', %s::text,
                       'instagram_code', %s::text, 'instagram_retryable', %s::boolean), updated_at = now()
                   where key = %s and payload->>'status' = 'uploading' and not (payload ? 'video_id')
                     and (%s::text is null or (payload->>'instagram_checks' = %s and payload ? 'instagram_next_check'))""",
                (code.split("/")[0] in {"ERROR", "EXPIRED"}, stage, code, retryable, self._upload_db_key(key),
                 str(check) if check is not None else None, str(check)),
            )

    def record_threads_error(self, key, stage, code):
        with self._connection() as connection:
            connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload || jsonb_build_object('threads_stage', %s::text, 'threads_code', %s::text),
                       updated_at = now()
                   where key = %s and payload->>'status' = 'uploading' and not (payload ? 'video_id')""",
                (stage, code, self._upload_db_key(key)),
            )

    def latest_tiktok_request(self) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                """select payload ->> 'request_id' from tak_auto_private.youtube_shorts_state
                   where key like 'upload:%' and payload ->> 'request_id' <> ''
                   order by updated_at desc, key desc limit 1""",
            ).fetchone()
        return row[0] if row else None

    def claim_tiktok_auth_retry(self, key: str, reconnected_at: str) -> bool:
        """Reclaim only a rejected initialization after the same account reconnected."""
        with self._connection() as connection:
            row = connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = (payload - 'tiktok_error' - 'tiktok_failed')
                                 || jsonb_build_object('tiktok_retried_after_auth', true),
                       updated_at = now()
                   where key = %s and payload ->> 'status' = 'uploading'
                     and payload ->> 'tiktok_error' = 'access_token_invalid'
                     and not (payload ? 'request_id' or payload ? 'video_id')
                     and updated_at < %s::timestamptz
                   returning key""",
                (self._upload_db_key(key), reconnected_at),
            ).fetchone()
            return row is not None

    def complete_upload(self, key: str, video_id: str):
        key = self._upload_db_key(key)
        with self._connection() as connection:
            connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = jsonb_build_object('status', 'uploaded', 'video_id', %s::text), updated_at = now()
                   where key = %s""", (video_id, key),
            )


    def record_tiktok_direct_request(self, key: str, request_id: str, *, buffer_post=False):
        with self._connection() as connection:
            row = connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload || jsonb_build_object('request_id', %s::text, 'buffer_post', %s::boolean),
                       updated_at = now()
                   where key = %s and payload->>'status' = 'uploading' and not (payload ? 'request_id')
                   returning key""", (request_id, buffer_post, self._upload_db_key(key)),
            ).fetchone()
            if not row:
                raise ValueError("TikTok 접수 기록을 저장할 수 없습니다.")

    def record_manual_tiktok(self, key: str, video_id: str):
        with self._connection() as connection:
            row = connection.execute(
                """insert into tak_auto_private.youtube_shorts_state (key, payload)
                   values (%s, jsonb_build_object('status', 'manual', 'video_id', %s::text))
                   on conflict (key) do nothing returning key""", (self._upload_db_key(key), video_id),
            ).fetchone()
        if not row and self.read_upload(key).get("video_id") != video_id:
            raise ValueError("이 영상에 다른 TikTok 게시 기록이 있습니다.")

    def record_upload_request(self, key: str, request_id: str, encrypted_url: str, lease_id: str):
        with self._connection() as connection:
            connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload || jsonb_build_object(
                       'request_id', %s::text, 'encrypted_upload_url', %s::text,
                       'upload_url_expires_at', now() + interval '1 hour',
                       'upload_lease_id', %s::text, 'upload_lease_until', now() + interval '4 minutes'
                   ), updated_at = now()
                   where key = %s and payload ->> 'status' = 'uploading'""",
                (request_id, encrypted_url, lease_id, self._upload_db_key(key)),
            )

    def claim_tiktok_transfer(self, key: str, request_id: str, lease_id: str) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload || jsonb_build_object(
                       'upload_lease_id', %s::text, 'upload_lease_until', now() + interval '4 minutes'
                   )
                   where key = %s and payload ->> 'request_id' = %s
                     and payload ->> 'status' = 'uploading' and payload ? 'encrypted_upload_url'
                     and (payload ->> 'upload_url_expires_at')::timestamptz > now()
                     and coalesce((payload ->> 'upload_lease_until')::timestamptz, '-infinity') <= now()
                   returning key""",
                (lease_id, self._upload_db_key(key), request_id),
            ).fetchone()
            return row is not None

    def release_tiktok_transfer(self, key: str, lease_id: str):
        with self._connection() as connection:
            connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload - 'upload_lease_id' - 'upload_lease_until'
                   where key = %s and payload ->> 'upload_lease_id' = %s""",
                (self._upload_db_key(key), lease_id),
            )

    def record_upload_failure(self, key: str, code: str, *, confirmed: bool):
        with self._connection() as connection:
            connection.execute(
                """update tak_auto_private.youtube_shorts_state
                   set payload = payload || jsonb_build_object('tiktok_error', %s::text, 'tiktok_failed', %s::boolean),
                       updated_at = now()
                   where key = %s and payload ->> 'status' = 'uploading'""",
                (code, confirmed, self._upload_db_key(key)),
            )


class YouTubeChannelVault(OAuthTokenVault):
    """Use the existing encrypted vault format, stored in a private database row."""

    def __init__(self, store: YouTubeWorkflowStore, encryption_key: str):
        super().__init__(Path("."), encryption_key)
        self.store = store

    def _load(self):
        try:
            encrypted = self.store.read_connection()
            if encrypted is None:
                return {}
            rows = json.loads(self.fernet.decrypt(encrypted.encode("ascii")))
            if not isinstance(rows, dict) or not isinstance(rows.get("youtube_shorts", {}), dict):
                raise ValueError("invalid OAuth document")
            return rows
        except DocumentStoreError as error:
            raise SocialOAuthError(str(error)) from None
        except Exception:
            raise SocialOAuthError("YouTube 연결 저장소의 암호화 키나 데이터를 확인하세요.") from None

    def _save(self, rows):
        encrypted = self.fernet.encrypt(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
        try:
            self.store.write_connection(encrypted.decode("ascii"))
        except DocumentStoreError as error:
            raise SocialOAuthError(str(error)) from None


def verified_upload_channel(vault: YouTubeChannelVault) -> dict:
    channel = vault.get("youtube_shorts")
    if not channel or not channel.get("refresh_token"):
        raise ValueError("먼저 유튜브 채널을 연결하세요.")
    scopes = str(channel.get("granted_scopes", "")).replace(",", " ").split()
    if UPLOAD_SCOPE not in scopes:
        raise ValueError("업로드 권한을 포함해 유튜브 채널을 다시 연결하세요.")
    return channel


def sign_review(fields: dict, channel: dict, secret: bytes) -> str:
    title = fields.get("title")
    description = fields.get("description")
    digest = fields.get("digest")
    size = fields.get("size")
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 100 or any(c in title for c in "<>"):
        raise ValueError("제목은 꺾쇠 없이 1~100자로 입력하세요.")
    if not isinstance(description, str) or len(description.encode("utf-8")) > 5000 or any(c in description for c in "<>"):
        raise ValueError("설명은 꺾쇠 없이 UTF-8 5,000바이트 이하로 입력하세요.")
    description = shorts_description_with_blog(description)
    if len(description.encode("utf-8")) > 5000:
        raise ValueError("블로그 주소를 포함한 설명이 5,000바이트를 넘습니다. 설명을 줄여 주세요.")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("영상 검증 정보를 확인할 수 없습니다.")
    if type(size) is not int or not 12 <= size <= MAX_VIDEO_BYTES:
        raise ValueError("100MB 이하의 MP4 영상을 선택하세요.")
    payload = {"title": title.strip(), "description": description, "digest": digest, "size": size,
               "channel": channel["account_id"], "connected_at": channel["connected_at"], "expires": int(time.time()) + 900}
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    return encoded + "." + hmac.digest(secret, encoded.encode("ascii"), "sha256").hex()


def verify_review(ticket: str, channel: dict, secret: bytes) -> dict:
    try:
        encoded, signature = ticket.split(".", 1)
        if not re.fullmatch(r"[0-9a-f]{64}", signature) or not hmac.compare_digest(
            signature, hmac.digest(secret, encoded.encode("ascii"), "sha256").hex(),
        ):
            raise ValueError
        review = json.loads(base64.urlsafe_b64decode(encoded))
        if (review["expires"] < time.time() or review["channel"] != channel["account_id"]
                or review["connected_at"] != channel["connected_at"]):
            raise ValueError
        return review
    except (ValueError, KeyError, AttributeError):
        raise ValueError("미리보기가 만료됐거나 연결이 바뀌었습니다. 영상을 다시 검토하세요.") from None


def daily_news_upload_key(channel_id, title, *, now=None):
    zone = ZoneInfo("Asia/Seoul")
    day = (now or datetime.now(zone)).astimezone(zone).date().isoformat()
    new_title = re.fullmatch(r"오늘의 1분뉴스 \| (\d{4}-\d{2}-\d{2})(?: ([12])/[12])?", title)
    old_title = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) 오늘의 뉴스 ([12])/[12]", title)
    match = new_title or old_title
    if match is None:
        return None
    if match[1] != day:
        raise ValueError("오늘의 뉴스 날짜가 현재 한국 날짜와 다릅니다.")
    return f"daily-news:{channel_id}:{day}:{match[2] or '1'}"


def upload_reviewed_video(stream, length: int, review: dict, client: YouTubeClient, store: YouTubeWorkflowStore) -> str:
    if length != review["size"]:
        raise ValueError("검토한 영상과 파일 크기가 다릅니다.")
    with TemporaryDirectory(prefix="tak-shorts-") as directory:
        path = Path(directory) / "approved.mp4"
        digest = hashlib.sha256()
        with path.open("wb") as target:
            header = stream.read(12)
            if len(header) != 12 or header[4:8] != b"ftyp":
                raise ValueError("올바른 MP4 영상이 아닙니다.")
            target.write(header)
            digest.update(header)
            remaining = length - len(header)
            while remaining:
                part = stream.read(min(remaining, 1024 * 1024))
                if not part:
                    raise ValueError("영상 전송이 완료되지 않았습니다.")
                target.write(part)
                digest.update(part)
                remaining -= len(part)
        if not hmac.compare_digest(digest.hexdigest(), review["digest"]):
            raise ValueError("검토한 영상과 전송된 영상이 다릅니다.")
        identity = hashlib.sha256((review["channel"] + ":" + review["digest"]).encode()).hexdigest()
        key = daily_news_upload_key(review["channel"], review["title"]) or "upload:" + identity
        existing = store.claim_upload(key)
        if existing is not None:
            if existing.get("status") == "uploaded":
                return existing["video_id"]
            raise ValueError("이 영상은 업로드 처리 중이거나 결과가 확인되지 않았습니다. YouTube Studio에서 확인하세요.")
        # Keep the claim if the result is uncertain, including a process restart.
        result = client.upload_short(
            video_path=path, title=review["title"], description=review["description"], privacy_status="private",
        )
        store.complete_upload(key, result.video_id)
        return result.video_id
