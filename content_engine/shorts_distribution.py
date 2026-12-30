"""Review receipts and an approval-only dispatch for a registered short video."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

import jwt

from scripts.review_and_send_short import (
    MAX_THREADS_CAPTION, MODES, apply_youtube_cover, destinations, digest, linked, print_review,
)
from scripts.run_daily_news_shorts import upload_client

from .social_oauth import SocialOAuthClient, SocialOAuthError, TOKEN_FILE_NAME, _fernet
from . import buffer_tiktok
from .social_oauth_storage import open_social_token_vault
from .trend_publishers import InstagramPublishUncertainError
from .threads_publisher import ThreadsAPIError
from .instagram_publisher import InstagramClient
from .publishing_queue import PermanentPublishError
from .tiktok_publisher import TikTokAPIError, TikTokClient, TikTokPublishRejectedError

PURPOSE = "tak-auto-shorts-distribution"
PROVIDERS = {"youtube": "youtube_shorts", "threads": "threads",
             "instagram": "instagram_reels", "tiktok": "tiktok"}
SCOPES = {
    "youtube": {"https://www.googleapis.com/auth/youtube.upload"},
    "threads": {"threads_content_publish"},
    "instagram": {"instagram_business_basic", "instagram_business_content_publish"},
    "tiktok": {"video.upload"},
}
PUBLIC_PLATFORMS = ("youtube", "threads", "instagram")
PUBLIC_MODES = frozenset({"public", "daily_public", "public_selected"})
TIKTOK_PRIVACY = {"SELF_ONLY": "나만 보기", "PUBLIC_TO_EVERYONE": "전체 공개",
                  "MUTUAL_FOLLOW_FRIENDS": "맞팔 친구", "FOLLOWER_OF_CREATOR": "팔로워"}
TIKTOK_FEATURES = {"comment": "댓글", "duet": "듀엣", "stitch": "이어붙이기"}


def review_targets(connections):
    targets = {}
    for platform, provider in PROVIDERS.items():
        row = connections.get(provider) or {}
        scopes = set(str(row.get("granted_scopes", "")).replace(",", " ").split())
        direct = platform == "tiktok" and "video.publish" in scopes
        if row.get("account_id") and (SCOPES[platform] <= scopes or direct):
            targets[platform] = {
                "id": str(row["account_id"]),
                "name": str(row.get("account_name") or row["account_id"]),
                "connected_at": str(row.get("connected_at") or ""),
            }
            if direct:
                targets[platform]["direct"] = True
    return targets


def tiktok_review(asset, account, *, data_dir):
    from mutagen.mp4 import MP4
    from mutagen import MutagenError

    if not account.get("direct") and not account.get("buffer"):
        raise ValueError("TikTok 직접 게시 권한으로 다시 연결하세요.")
    try:
        duration = MP4(asset.path).info.length
    except (MutagenError, OSError, ValueError):
        raise ValueError("TikTok 게시용 MP4의 재생 시간을 확인하세요.") from None
    if account.get("buffer"):
        client, channel = buffer_tiktok.connection(data_dir)
        if not client or channel != account["buffer"] or client.channel(channel["username"]) != channel:
            raise ValueError("Buffer의 TikTok 계정을 다시 연결하세요.")
        if not 3 <= duration <= 600 or asset.path.stat().st_size > 100_000_000:
            raise ValueError("Buffer에는 3초~10분, 100MB 이하의 MP4를 선택하세요.")
        return {"username": channel["username"], "nickname": account["name"], "duration": duration,
                "privacy": ["PUBLIC_TO_EVERYONE"], "features": [], "buffer": True}
    row = linked("tiktok", "video.publish", account["id"], data_dir=data_dir)
    creator = TikTokClient(access_token=row["access_token"], open_id=account["id"]).creator_info()
    if not 0 < duration <= creator.get("max_video_post_duration_sec", 0):
        raise ValueError("TikTok 계정의 허용 영상 길이를 확인하세요.")
    username = str(creator.get("creator_username") or "")
    if not re.fullmatch(r"[\w.]+", username):
        raise ValueError("TikTok 계정 이름을 확인할 수 없습니다.")
    options = [key for key in TIKTOK_PRIVACY if key in creator["privacy_level_options"]]
    if os.getenv("TAK_AUTO_TIKTOK_AUDITED") != "true":
        options = [key for key in options if key == "SELF_ONLY"]
    if not options:
        raise ValueError("이 계정에서 허용된 TikTok 공개 범위가 없습니다.")
    return {"username": username, "nickname": str(creator.get("creator_nickname") or username),
            "duration": duration, "privacy": options,
            "features": [key for key in TIKTOK_FEATURES if not creator.get(key + "_disabled")]}


def approve_tiktok(draft, form):
    settings = draft.get("tiktok_direct")
    account = draft["accounts"]["tiktok"]
    if (not settings or draft["mode"] != "public_selected"
            or bool(settings.get("buffer")) != bool(account.get("buffer"))
            or not (account.get("direct") or account.get("buffer"))):
        raise ValueError("TikTok 직접 게시 권한으로 다시 검토하세요.")
    privacy = form.get("tiktok_privacy", [])
    enabled = form.get("tiktok_feature", [])
    if len(privacy) != 1 or privacy[0] not in settings["privacy"] or not set(enabled) <= set(settings["features"]):
        raise ValueError("TikTok 공개 범위와 상호작용 설정을 확인하세요.")
    if form.get("tiktok_music") != ["yes"] or form.get("tiktok_commercial") != ["no"]:
        raise ValueError("TikTok 음악 사용 동의와 홍보 여부를 확인하세요.")
    settings.update(privacy_level=privacy[0], enabled=enabled, is_aigc=form.get("tiktok_ai") == ["yes"])


def manual_tiktok_key(sha):
    return "tiktok-manual:" + sha


def check_tiktok_direct(draft, store, *, data_dir):
    if not draft.get("tiktok_direct"):
        raise ValueError("TikTok 직접 게시 기록이 없습니다.")
    key = _upload_key(draft, "tiktok")
    previous = store.read_upload(key) or {}
    if previous.get("video_id"):
        return {"state": "already_sent", "id": previous["video_id"]}
    request_id = previous.get("request_id")
    if not request_id:
        raise ValueError("TikTok 접수 ID가 없습니다.")
    if bool(previous.get("buffer_post")) != bool(draft["tiktok_direct"].get("buffer")):
        raise ValueError("기존 접수의 게시 경로가 다릅니다. 기존 서비스에서 상태를 확인하세요.")
    if draft["tiktok_direct"].get("buffer"):
        client, channel = buffer_tiktok.connection(data_dir)
        if not client or channel != draft["accounts"]["tiktok"]["buffer"]:
            raise ValueError("Buffer 채널을 다시 확인하세요.")
        result = client.status(request_id, channel, publish_at=draft.get("publish_at", ""))
        if result["state"] == "posted":
            store.complete_upload(key, request_id)
        return result
    account = draft["targets"]["tiktok"]
    row = linked("tiktok", "video.publish", account, data_dir=data_dir)
    result = TikTokClient(access_token=row["access_token"], open_id=account).get_draft_status(request_id)
    state = {"PUBLISH_COMPLETE": "posted", "FAILED": "failed",
             "PROCESSING_DOWNLOAD": "processing", "PROCESSING_UPLOAD": "processing"}.get(result.status, "check_provider")
    if state == "posted":
        store.complete_upload(key, request_id)
    return {"state": state, "id": request_id, "reason": result.reason, "direct": True}


def schedule_time(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", value):
        raise ValueError("예약 날짜와 시간을 한국 시간으로 입력하세요.")
    try:
        stamp = datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Seoul"))
    except ValueError:
        raise ValueError("예약 날짜와 시간을 확인하세요.") from None
    if stamp <= datetime.now(timezone.utc) + timedelta(minutes=5):
        raise ValueError("예약 시각은 지금보다 5분 이상 뒤로 지정하세요.")
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _buffer_caption(text):
    """Keep the first five hashtags and count emoji as two UTF-16 units."""
    tags = list(re.finditer(r"#\w+", text))
    for tag in reversed(tags[5:]):
        start = tag.start()
        if start and text[start - 1] == " ":
            start -= 1
        text = text[:start] + text[tag.end():]
    text = text.strip()
    encoded = text.encode("utf-16-le")
    if len(encoded) <= 4400:
        return text
    excerpt = encoded[:4398].decode("utf-16-le", errors="ignore").rstrip()
    if re.search(r"#\w*$", excerpt):
        excerpt = excerpt.rsplit("#", 1)[0].rstrip()
    return excerpt + "…"


def prepare_review(asset, selected, configs, title, caption, secret, *, mode="selected", replacement_id="",
                   cover_id="", direct=None, manual_url="", scheduled_local="", opening_title="", media_store=None):
    if mode in {"public", "daily_public"}:
        include_tiktok = mode == "public" and "tiktok" in selected
        selected = [*PUBLIC_PLATFORMS, *(("tiktok",) if include_tiktok else ())]
        if any(key not in configs for key in selected):
            raise ValueError("일괄 배포에 필요한 연결 계정과 전송 권한을 확인하세요.")
    elif mode == "tiktok_record":
        if not re.fullmatch(r"https://www\.tiktok\.com/@[\w.]+/video/\d{15,22}/?", manual_url):
            raise ValueError("TikTok 영상의 전체 주소를 입력하세요.")
        selected = []
    elif mode not in {"selected", "public_selected"}:
        raise ValueError("지원하지 않는 배포 방식입니다.")
    if mode == "public_selected" and any(key not in PUBLIC_PLATFORMS for key in selected if key != "tiktok"):
        raise ValueError("연결된 게시 채널을 선택하세요.")
    if mode == "public_selected" and "tiktok" in selected and not direct:
        raise ValueError("TikTok 직접 게시 권한으로 다시 연결하세요.")
    if (not selected and mode != "tiktok_record") or len(selected) != len(set(selected)) or any(key not in configs for key in selected):
        raise ValueError("연결과 권한이 확인된 계정을 선택하세요.")
    if replacement_id and (mode != "selected" or selected != ["tiktok"]):
        raise ValueError("새 접수는 TikTok 초안 한 건만 검토할 수 있습니다.")
    approved = {key: configs[key] for key in selected}
    threads_caption = None
    if "threads" in approved and len(caption) > MAX_THREADS_CAPTION:
        excerpt = caption[:MAX_THREADS_CAPTION - 1].rstrip()
        # Stop before a cut-off word or hashtag when there is a nearby boundary.
        if len(excerpt) == MAX_THREADS_CAPTION - 1 and not caption[len(excerpt)].isspace():
            words = excerpt.rsplit(maxsplit=1)
            if len(words) == 2 and len(words[0]) >= MAX_THREADS_CAPTION - 40:
                excerpt = words[0]
        threads_caption = excerpt + "…"
    draft = print_review(asset.path, {key: row["id"] for key, row in approved.items()},
                         title, caption, asset.asset_id, threads_caption=threads_caption)
    draft["filename"] = asset.filename
    draft.pop("video")
    draft["accounts"] = approved
    draft["mode"] = mode
    if scheduled_local:
        if (mode != "public_selected" or not set(selected) <= {"youtube", "tiktok"}
                or ("tiktok" in selected and not (direct or {}).get("buffer"))):
            raise ValueError("예약 게시에는 YouTube와 Buffer로 연결된 TikTok만 선택하세요.")
        draft["publish_at"] = schedule_time(scheduled_local)
        draft["scheduled_local"] = scheduled_local
    if mode == "tiktok_record":
        draft["manual_url"] = manual_url.rstrip("/")
    if direct and "tiktok" in approved:
        if direct.get("buffer"):
            original = caption or title
            adapted = _buffer_caption(original)
            if adapted != original:
                draft["tiktok_caption"] = adapted
        draft["tiktok_direct"] = direct
    if cover_id:
        draft["cover_id"] = cover_id
    if replacement_id:
        draft["tiktok_replacement_id"] = replacement_id
    if opening_title and mode == "public_selected":
        from .shorts_opening import opening_copy
        if getattr(asset, "source_sha256", ""):
            raise ValueError("첫 화면 제목은 원본 영상에서 다시 만들어 주세요.")
        video = opening_copy(media_store, asset, draft["sha256"], opening_title)
        draft.update(source_sha256=draft["sha256"], opening_title=video.opening_title,
                     asset_id=video.asset_id, sha256=video.sha256)
        if cover_id:
            draft["cover_asset_id"] = asset.asset_id
    now = datetime.now(timezone.utc)
    ticket = jwt.encode({"aud": PURPOSE, "iat": now, "exp": now + timedelta(minutes=15),
                         "draft": draft}, secret, algorithm="HS256")
    return draft, ticket


def open_review(ticket, secret, current):
    try:
        draft = jwt.decode(ticket, secret, audience=PURPOSE, algorithms=["HS256"],
                           options={"require": ["exp", "iat", "aud"]})["draft"]
    except (jwt.PyJWTError, KeyError, TypeError):
        raise ValueError("검토 정보가 만료됐습니다. 영상과 게시 내용을 다시 검토하세요.") from None
    if any(current.get(key) != account for key, account in draft["accounts"].items()):
        raise ValueError("검토 이후 연결 계정이 변경됐습니다. 다시 검토하세요.")
    return draft


def _upload_key(draft, platform):
    source = draft.get("source_sha256", draft["sha256"])
    identity = f"fanout:{platform}:{draft['targets'][platform]}:{source}"
    if platform == "tiktok" and draft.get("tiktok_replacement_id"):
        identity += f":replacement:{draft['tiktok_replacement_id']}"
    return f"upload:{sha256(identity.encode('utf-8')).hexdigest()}"


def _youtube_receipt(identity, store, previous):
    # The uploader persists the video ID before checking visibility and applying the cover.
    if not previous.get("video_id"):
        key = f"fanout-youtube:{identity['targets']['youtube']}:{identity['sha256']}"
        upload = store.read_upload(key) or {}
        if upload.get("video_id"):
            previous = upload
    video_id = previous.get("video_id")
    if not video_id:
        return None
    row = {"id": video_id, "state": "check_youtube_visibility"}
    try:
        client, _ = upload_client()
        status = client.get_video_status(video_id)
        if status.found and status.upload_status not in {"failed", "rejected", "deleted"}:
            if status.privacy_status == "public":
                row["state"] = "already_public"
            elif status.publish_at:
                row.update(state="scheduled", message=status.publish_at)
    except (ValueError, RuntimeError, OSError):
        pass
    return row


def _instagram_receipt(previous, account_id):
    if previous.get("instagram_code") == "PUBLISHED":
        return {"state": "posted", "id": previous["instagram_container"]}
    if previous.get("instagram_next_check"):
        return {"state": "processing", "id": previous["instagram_container"],
                "message": "Instagram 게시 결과 확인 중" if previous["instagram_stage"] == "최종 게시"
                else "기존 접수로 자동 확인 후 게시합니다."}
    if previous.get("instagram_retryable") and previous.get("instagram_account"):
        return {"state": "failed", "reason": previous["instagram_code"], "retryable": True,
                "resume": bool(previous.get("instagram_container")), "id": previous.get("instagram_container")}
    row = {"state": "check_provider", "stage": previous.get("instagram_stage", ""),
           "reason": previous.get("instagram_code", "")}
    if previous.get("instagram_retryable"):
        row["state"] = "failed"
    container = previous.get("instagram_container")
    if not container:
        return row
    row["id"] = container
    try:
        client = InstagramClient.from_environment_or_oauth()
        if client.instagram_user_id != account_id:
            return row
        code = client.reel_status(container)
        if code == "PUBLISHED":
            return {"state": "posted", "id": container}
        if code == "FINISHED":
            return {"state": "ready_to_publish", "id": container}
        if code == "IN_PROGRESS":
            return {"state": "processing", "id": container}
        if code in {"ERROR", "EXPIRED"}:
            row.update(state="failed", stage="영상 처리", reason=code)
    except (ValueError, RuntimeError, OSError):
        row["message"] = "Instagram 상태 조회 실패 · 기존 접수 보존"
    return row


def read_receipts(asset, configs, store, *, data_dir=None):
    """Look up the existing per-account claims without starting a publish or a retry."""
    source = getattr(asset, "source_sha256", "") or digest(asset.path)
    identity = {"sha256": source, "targets": {k: account["id"] for k, account in configs.items()}}
    results = {}
    for platform in identity["targets"]:
        previous = store.read_upload(_upload_key(identity, platform)) or {}
        if platform == "youtube":
            youtube = _youtube_receipt(identity, store, previous)
            if youtube:
                results[platform] = youtube
                continue
        if platform == "tiktok":
            manual = store.read_upload(manual_tiktok_key(identity["sha256"]))
            if manual:
                results[platform] = {"state": "manual", "id": manual["video_id"]}
                continue
        if not previous:
            results[platform] = {"state": "no_attempt"}
            continue
        saved_id = previous.get("video_id")
        row = {"state": "already_sent" if saved_id else "check_provider",
               "id": saved_id or previous.get("request_id")}
        if not saved_id and platform == "instagram":
            row = _instagram_receipt(previous, identity["targets"][platform])
        if not saved_id and platform == "tiktok":
            row["reason"] = previous.get("tiktok_error", "")
            if previous.get("tiktok_failed"):
                row["state"] = "failed"
            if previous.get("buffer_post") and row["id"] and data_dir is not None:
                try:
                    client, channel = buffer_tiktok.connection(data_dir)
                    if client and channel == configs[platform].get("buffer"):
                        row = client.status(row["id"], channel)
                except (RuntimeError, ValueError, OSError, KeyError):
                    row["message"] = "Buffer 상태 조회 실패 · 기존 접수 보존"
        if not saved_id and platform == "threads":
            row.update(stage=previous.get("threads_stage", ""), reason=previous.get("threads_code", ""))
            if not row["stage"]:
                row["message"] = "전송 시작 기록만 있음 · 게시물 확인 필요"
        results[platform] = row
    return results


def retry_youtube_cover(draft, media_store, upload_store):
    """Apply an approved cover to its recorded upload without publishing any video."""
    channel_id = draft["targets"].get("youtube")
    cover_id = draft.get("cover_id")
    if not channel_id or not cover_id:
        raise ValueError("검토한 YouTube 썸네일이 없습니다.")
    previous = upload_store.read_upload(_upload_key(draft, "youtube")) or {}
    video_id = previous.get("video_id")
    if not video_id:
        raise ValueError("기존 YouTube 영상의 게시 기록을 찾지 못했습니다. YouTube Studio에서 확인하세요.")
    cover = media_store.cover_bytes(draft.get("cover_asset_id", draft["asset_id"]), cover_id)
    client, _ = upload_client()
    if client.get_channel_profile().channel_id != channel_id:
        raise ValueError("YouTube 연결 채널이 검토한 채널과 다릅니다.")
    return {"youtube": {"state": "already_sent", "id": video_id,
                        "cover": apply_youtube_cover(client, video_id, cover)}}


def _tiktok_replacement_allowed(previous, result):
    return (not previous.get("encrypted_upload_url") and not previous.get("video_id")
            and result.uploaded_bytes == 0 and result.status == "PROCESSING_UPLOAD")


_TIKTOK_DRAFT_STATES = {
    "SEND_TO_USER_INBOX": "inbox_draft", "PUBLISH_COMPLETE": "posted_in_app",
    "FAILED": "failed", "PROCESSING_UPLOAD": "processing", "PROCESSING_DOWNLOAD": "processing",
}


def lookup_latest_tiktok_request(account, store, *, data_dir):
    """Read the provider status of an existing receipt even if its MP4 is unavailable."""
    request_id = store.latest_tiktok_request()
    if not request_id:
        return {"state": "no_attempt"}
    row = linked("tiktok", "video.upload", account["id"], data_dir=data_dir)
    rejected_token = row["access_token"]
    try:
        result = TikTokClient(access_token=rejected_token, open_id=account["id"]).get_draft_status(request_id)
    except TikTokAPIError as error:
        if error.code != "access_token_invalid":
            return {"state": "check_provider", "id": request_id, "reason": error.code}
        try:
            vault = open_social_token_vault(data_dir / TOKEN_FILE_NAME, os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))
            refreshed = vault.refresh_tiktok_access(account["id"], rejected_token, SocialOAuthClient().refresh_tiktok)
        except SocialOAuthError:
            return {"state": "check_provider", "id": request_id, "reason": "tiktok_reconnect_required"}
        try:
            result = TikTokClient(access_token=refreshed, open_id=account["id"]).get_draft_status(request_id)
        except TikTokAPIError as retry_error:
            return {"state": "check_provider", "id": request_id, "reason": retry_error.code}
    return {"state": _TIKTOK_DRAFT_STATES.get(result.status, "check_provider"),
            "id": request_id, "reason": result.reason, "uploaded_bytes": result.uploaded_bytes}


def lookup_tiktok_draft(asset, account, store, *, data_dir, resume=False):
    """Read or explicitly continue an existing TikTok upload for this account and file."""
    identity = {"targets": {"tiktok": account["id"]}, "sha256": digest(asset.path)}
    key = _upload_key(identity, "tiktok")
    previous = store.read_upload(key)
    if previous is None:
        return {"state": "no_attempt"}
    replacement = None
    if previous.get("request_id") and not previous.get("encrypted_upload_url") and not previous.get("video_id"):
        replacement_key = _upload_key({**identity, "tiktok_replacement_id": previous["request_id"]}, "tiktok")
        replacement = store.read_upload(replacement_key)
        if replacement is not None:
            key, previous = replacement_key, replacement
    request_id = previous.get("request_id") or previous.get("video_id")
    if previous.get("status") == "uploaded" and previous.get("video_id"):
        return {"state": "inbox_draft", "id": request_id}
    if previous.get("tiktok_failed"):
        return {"state": "failed", "id": request_id, "reason": previous.get("tiktok_error")}
    if not request_id:
        return {"state": "missing_request_id", "reason": previous.get("tiktok_error")}

    row = linked("tiktok", "video.upload", account["id"], data_dir=data_dir)
    client = TikTokClient(access_token=row["access_token"], open_id=account["id"])
    try:
        result = client.get_draft_status(request_id)
    except TikTokAPIError as error:
        return {"state": "check_provider", "id": request_id, "reason": error.code}
    encrypted_url = previous.get("encrypted_upload_url")
    expires_at = previous.get("upload_url_expires_at")
    can_resume = bool(encrypted_url and expires_at
                      and datetime.fromisoformat(expires_at) > datetime.now(timezone.utc)
                      and result.status == "PROCESSING_UPLOAD"
                      and result.uploaded_bytes is not None
                      and result.uploaded_bytes < asset.path.stat().st_size)
    if resume and can_resume:
        from cryptography.fernet import InvalidToken

        lease_id = uuid4().hex
        if store.claim_tiktok_transfer(key, request_id, lease_id):
            try:
                cipher = _fernet(os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))
                upload_url = cipher.decrypt(encrypted_url.encode("ascii")).decode("utf-8")
                client.resume_video_draft(asset.path, request_id, upload_url)
                store.complete_upload(key, request_id)
                return {"state": "inbox_draft", "id": request_id}
            except TikTokAPIError as error:
                failed = isinstance(error, TikTokPublishRejectedError)
                store.record_upload_failure(key, error.code, confirmed=failed)
                return {"state": "failed" if failed else "check_provider", "id": request_id,
                        "reason": error.code, "can_resume": not failed}
            except (InvalidToken, UnicodeError):
                return {"state": "resume_unavailable", "id": request_id}
            finally:
                store.release_tiktok_transfer(key, lease_id)
        return {"state": "resume_unavailable", "id": request_id}

    status = {"state": _TIKTOK_DRAFT_STATES.get(result.status, "check_provider"), "id": request_id,
              "reason": result.reason or (previous.get("tiktok_error") if result.status == "PROCESSING_UPLOAD" else ""),
              "uploaded_bytes": result.uploaded_bytes}
    if can_resume:
        status["can_resume"] = True
        if previous.get("tiktok_error") == "unrecognized_upload_host":
            from cryptography.fernet import InvalidToken

            try:
                cipher = _fernet(os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))
                upload_url = cipher.decrypt(encrypted_url.encode("ascii")).decode("utf-8")
                status["upload_host"] = urlsplit(upload_url).hostname
            except (InvalidToken, UnicodeError, ValueError):
                pass
    elif result.status == "PROCESSING_UPLOAD" and result.uploaded_bytes is not None and not encrypted_url:
        status["session_missing"] = True
    if replacement is None and _tiktok_replacement_allowed(previous, result):
        status["can_replace"] = True
    return status


def _verify_tiktok_replacement(draft, store, *, data_dir):
    account = draft["accounts"]["tiktok"]
    base = {key: value for key, value in draft.items() if key != "tiktok_replacement_id"}
    old = store.read_upload(_upload_key(base, "tiktok"))
    request_id = draft["tiktok_replacement_id"]
    if not old or old.get("request_id") != request_id:
        raise ValueError("기존 TikTok 접수 기록이 변경됐습니다. 다시 검토하세요.")
    row = linked("tiktok", "video.upload", account["id"], data_dir=data_dir)
    client = TikTokClient(access_token=row["access_token"], open_id=account["id"])
    if not _tiktok_replacement_allowed(old, client.get_draft_status(request_id)):
        raise ValueError("기존 접수가 0바이트의 복구 불가 상태인지 확인할 수 없습니다.")


def dispatch_review(draft, clip, store, *, data_dir, instagram_retry=False):
    if draft.get("publish_at") and schedule_time(draft["scheduled_local"]) != draft["publish_at"]:
        raise ValueError("예약 시간이 변경됐습니다. 다시 검토하세요.")
    # Production uses the same persistent database as the private YouTube flow.
    if instagram_retry and (draft.get("mode") != "public_selected" or set(draft["targets"]) != {"instagram"}):
        raise ValueError("Instagram만 선택해 다시 검토해 주세요.")
    tiktok_request_id = None
    tiktok_lease = uuid4().hex

    def record_tiktok_request(request_id, upload_url):
        nonlocal tiktok_request_id
        tiktok_request_id = request_id
        cipher = _fernet(os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))
        encrypted_url = cipher.encrypt(upload_url.encode("utf-8")).decode("ascii")
        store.record_upload_request(_upload_key(draft, "tiktok"), request_id, encrypted_url, tiktok_lease)

    public = draft.get("mode") in PUBLIC_MODES
    calls = destinations(draft, clip, None, approved_web_review=True, data_dir=data_dir,
                         tiktok_initialized=record_tiktok_request, public=public)

    def unpack_result(result):
        if isinstance(result, tuple):
            video_id, cover = result
            return {"id": video_id, "cover": cover}
        return {"id": result}

    def send(platform, call):
        key = _upload_key(draft, platform)
        direct = platform == "tiktok" and draft.get("tiktok_direct")
        if direct:
            manual = store.read_upload(manual_tiktok_key(draft.get("source_sha256", draft["sha256"])))
            if manual:
                return {"state": "manual", "id": manual["video_id"]}
        if platform == "tiktok" and draft.get("tiktok_replacement_id") and store.read_upload(key) is None:
            _verify_tiktok_replacement(draft, store, data_dir=data_dir)
        container_id = ""
        if instagram_retry:
            claim = store.claim_instagram_retry(key)
            if not claim:
                raise ValueError("기존 접수 상태가 변경됐습니다. Instagram에서 게시 여부를 확인하세요.")
            container_id = claim.get("instagram_container", "")
            previous = None
        else:
            previous = store.claim_upload(key)
        if (platform == "tiktok" and previous and previous.get("tiktok_error") == "access_token_invalid"
                and not previous.get("request_id") and not previous.get("video_id")):
            reconnected_at = draft["accounts"]["tiktok"].get("connected_at")
            if reconnected_at and store.claim_tiktok_auth_retry(key, reconnected_at):
                previous = None
        if previous is not None:
            saved_id = previous.get("video_id")
            if platform == "youtube" and saved_id and draft.get("publish_at"):
                return {"state": "already_sent", "id": saved_id, "message": "기존 영상의 예약은 YouTube Studio에서 확인하세요."}
            if public and platform == "youtube" and saved_id:
                try:
                    result = call(saved_id)
                except (ValueError, OSError, RuntimeError):
                    return {"state": "check_youtube_visibility", "id": saved_id}
                return {"state": "already_public", "id": saved_id,
                        **(unpack_result(result) if isinstance(result, tuple) else {})}
            existing = {"state": "already_sent" if saved_id else "check_provider",
                        "id": saved_id or previous.get("request_id")}
            if previous.get("tiktok_error"):
                existing["reason"] = previous["tiktok_error"]
            if platform == "threads" and not saved_id:
                existing.update(stage=previous.get("threads_stage", ""), reason=previous.get("threads_code", ""))
            if (direct and not saved_id and previous.get("request_id")
                    and bool(previous.get("buffer_post")) == bool(direct.get("buffer"))):
                existing["direct"] = True
            if platform == "instagram" and not saved_id:
                if previous.get("instagram_next_check") or previous.get("instagram_code") == "PUBLISHED":
                    return _instagram_receipt(previous, draft["targets"]["instagram"])
                existing["resume"] = bool(previous.get("instagram_container"))
                if existing["resume"]:
                    existing["id"] = previous["instagram_container"]
                legacy_container = set(previous) == {"status", "instagram_container"}
                existing.update(stage=previous.get("instagram_stage", ""), reason=previous.get("instagram_code", ""),
                                retryable=previous.get("instagram_retryable", legacy_container or previous == {"status": "uploading"}))
            if platform == "threads" and not saved_id:
                existing.update(stage=previous.get("threads_stage", ""), reason=previous.get("threads_code", ""))
                if not existing["stage"]:
                    existing["message"] = "전송 시작 기록만 있음 · 게시물 확인 필요"
            if saved_id and draft.get("cover_id") and platform in {"instagram", "youtube"}:
                existing["cover"] = "existing"
            return existing
        try:
            if direct:
                def record_direct(request_id):
                    nonlocal tiktok_request_id
                    tiktok_request_id = request_id
                    store.record_tiktok_direct_request(key, request_id, buffer_post=bool(direct.get("buffer")))

                result = call(on_initialized=record_direct)
                if direct.get("buffer"):
                    if result["state"] == "posted":
                        store.complete_upload(key, result["id"])
                    if result["state"] == "scheduled":
                        result["message"] = draft["scheduled_local"].replace("T", " ") + " 한국 시간"
                    return result
                store.complete_upload(key, result.post_id or result.publish_id)
                return {"state": "posted", "id": result.post_id or result.publish_id}
            if platform == "instagram":
                def save_container(value):
                    nonlocal container_id
                    store.record_instagram_container(key, value, draft["targets"]["instagram"])
                    container_id = value

                remote_id = call(container_id=container_id, on_container=save_container)
                if remote_id is None and container_id:
                    return {"state": "processing", "id": container_id,
                            "message": "화면을 닫아도 처리 완료 후 자동 게시합니다."}
            else:
                remote_id = call()
        except ThreadsAPIError as error:
            store.record_threads_error(key, error.stage, error.code)
            return {"state": "check_provider", "stage": error.stage, "reason": error.code}
        except buffer_tiktok.BufferError as error:
            return {"state": "check_provider", "id": tiktok_request_id, "direct": True, "message": str(error)}
        except (InstagramPublishUncertainError, PermanentPublishError) as error:
            if platform != "instagram":
                return {"state": "check_provider", "id": None}
            stage = getattr(error, "stage", "계정 또는 게시 설정")
            code = getattr(error, "code", "configuration")
            retryable = stage in {"릴스 접수", "영상 처리", "계정 또는 게시 설정"} and code != "PUBLISHED"
            store.record_instagram_error(key, stage, code, retryable)
            return {"state": "failed" if retryable else "check_provider", "stage": stage,
                    "reason": code, "retryable": retryable, "resume": code == "timeout"}
        except TikTokAPIError as error:
            failed = platform == "tiktok" and isinstance(error, TikTokPublishRejectedError)
            if platform == "tiktok" and (error.code or failed):
                store.record_upload_failure(key, error.code, confirmed=failed)
            state = "failed" if failed else "processing" if error.code == "processing" else "check_provider"
            return {"state": state, "id": tiktok_request_id, "direct": bool(direct),
                    "reason": error.code}
        except (ValueError, OSError, RuntimeError):
            # The remote may have accepted this request. Keep the claim across restarts.
            return {"state": "check_provider",
                    "direct": bool(direct),
                    "id": tiktok_request_id if platform == "tiktok" else None}
        else:
            result = unpack_result(remote_id)
            store.complete_upload(key, result["id"])
            if platform == "youtube" and draft.get("publish_at"):
                return {"state": "scheduled", **result, "message": draft["scheduled_local"].replace("T", " ") + " 한국 시간"}
            return {"state": "inbox_draft" if platform == "tiktok" else "sent",
                    **result, "mode": MODES[platform]}
        finally:
            if platform == "tiktok" and tiktok_request_id and not direct:
                store.release_tiktok_transfer(key, tiktok_lease)

    if public:
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            pending = {platform: pool.submit(send, platform, call) for platform, call in calls.items()}
            results = {}
            for platform, future in pending.items():
                try:
                    results[platform] = future.result()
                except (RuntimeError, OSError, ValueError):
                    if instagram_retry:
                        raise
                    results[platform] = {"state": "check_provider", "message": "접수 기록을 다시 확인하세요."}
            return results
    return {platform: send(platform, call) for platform, call in calls.items()}
