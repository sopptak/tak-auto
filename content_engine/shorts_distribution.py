"""Review receipts and an approval-only dispatch for a registered short video."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import jwt

from scripts.review_and_send_short import MODES, destinations, digest, linked, print_review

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


def review_targets(connections):
    targets = {}
    for platform, provider in PROVIDERS.items():
        row = connections.get(provider) or {}
        scopes = set(str(row.get("granted_scopes", "")).replace(",", " ").split())
        if row.get("account_id") and SCOPES[platform] <= scopes:
            targets[platform] = {
                "id": str(row["account_id"]),
                "name": str(row.get("account_name") or row["account_id"]),
                "connected_at": str(row.get("connected_at") or ""),
            }
    return targets


def prepare_review(asset, selected, configs, title, caption, secret, *, mode="selected"):
    if mode == "public":
        include_tiktok = "tiktok" in selected
        selected = [*PUBLIC_PLATFORMS, *(("tiktok",) if include_tiktok else ())]
        if any(key not in configs for key in selected):
            raise ValueError("일괄 배포에 필요한 연결 계정과 전송 권한을 확인하세요.")
    elif mode != "selected":
        raise ValueError("지원하지 않는 배포 방식입니다.")
    if not selected or len(selected) != len(set(selected)) or any(key not in configs for key in selected):
        raise ValueError("연결과 권한이 확인된 계정을 선택하세요.")
    approved = {key: configs[key] for key in selected}
    if not title.strip() or len(title) > 100:
        raise ValueError("제목을 1~100자로 입력하세요.")
    draft = print_review(asset.path, {key: row["id"] for key, row in approved.items()},
                         title, caption, asset.asset_id)
    draft["filename"] = asset.filename
    draft.pop("video")
    draft["accounts"] = approved
    draft["mode"] = mode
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
    identity = f"fanout:{platform}:{draft['targets'][platform]}:{draft['sha256']}"
    return f"upload:{sha256(identity.encode('utf-8')).hexdigest()}"


def lookup_tiktok_draft(asset, account, store, *, data_dir):
    """Find the existing attempt by account and video content, without claiming an upload."""
    identity = {"targets": {"tiktok": account["id"]}, "sha256": digest(asset.path)}
    previous = store.read_upload(_upload_key(identity, "tiktok"))
    if previous is None:
        return {"state": "no_attempt"}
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
    states = {"SEND_TO_USER_INBOX": "inbox_draft", "PUBLISH_COMPLETE": "posted_in_app",
              "FAILED": "failed", "PROCESSING_UPLOAD": "processing", "PROCESSING_DOWNLOAD": "processing"}
    return {"state": states[result.status], "id": request_id, "reason": result.reason,
            "uploaded_bytes": result.uploaded_bytes}


def dispatch_review(draft, clip, store, *, data_dir):
    # Production uses the same persistent database as the private YouTube flow.
    tiktok_request_id = None

    def record_tiktok_request(request_id):
        nonlocal tiktok_request_id
        tiktok_request_id = request_id
        store.record_upload_request(_upload_key(draft, "tiktok"), request_id)

    public = draft.get("mode") == "public"
    calls = destinations(draft, clip, None, approved_web_review=True, data_dir=data_dir,
                         tiktok_initialized=record_tiktok_request, public=public)

    def send(platform, call):
        key = _upload_key(draft, platform)
        previous = store.claim_upload(key)
        if (platform == "tiktok" and previous and previous.get("tiktok_error") == "access_token_invalid"
                and not previous.get("request_id") and not previous.get("video_id")):
            reconnected_at = draft["accounts"]["tiktok"].get("connected_at")
            if reconnected_at and store.claim_tiktok_auth_retry(key, reconnected_at):
                previous = None
        if previous is not None:
            saved_id = previous.get("video_id")
            if public and platform == "youtube" and saved_id:
                try:
                    call(saved_id)
                except (ValueError, OSError, RuntimeError):
                    return {"state": "check_youtube_visibility", "id": saved_id}
                return {"state": "already_public", "id": saved_id}
            existing = {"state": "already_sent" if saved_id else "check_provider",
                        "id": saved_id or previous.get("request_id")}
            if previous.get("tiktok_error"):
                existing["reason"] = previous["tiktok_error"]
            return existing
        try:
            remote_id = call()
        except TikTokAPIError as error:
            failed = platform == "tiktok" and isinstance(error, TikTokPublishRejectedError)
            if platform == "tiktok" and (error.code or failed):
                store.record_upload_failure(key, error.code, confirmed=failed)
            return {"state": "failed" if failed else "check_provider", "id": tiktok_request_id,
                    "reason": error.code}
        except (ValueError, OSError, RuntimeError):
            # The remote may have accepted this request. Keep the claim across restarts.
            return {"state": "check_provider",
                    "id": tiktok_request_id if platform == "tiktok" else None}
        store.complete_upload(key, remote_id)
        return {"state": "inbox_draft" if platform == "tiktok" else "sent",
                "id": remote_id, "mode": MODES[platform]}

    if public:
        with ThreadPoolExecutor(max_workers=len(calls)) as pool:
            pending = {platform: pool.submit(send, platform, call) for platform, call in calls.items()}
        return {platform: future.result() for platform, future in pending.items()}
    return {platform: send(platform, call) for platform, call in calls.items()}
