"""Review receipts and an approval-only dispatch for a registered short video."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import jwt

from scripts.review_and_send_short import MODES, destinations, print_review

PURPOSE = "tak-auto-shorts-distribution"
PROVIDERS = {"youtube": "youtube_shorts", "threads": "threads",
             "instagram": "instagram_reels", "tiktok": "tiktok"}
SCOPES = {
    "youtube": {"https://www.googleapis.com/auth/youtube.upload"},
    "threads": {"threads_content_publish"},
    "instagram": {"instagram_business_basic", "instagram_business_content_publish"},
    "tiktok": {"video.upload"},
}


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


def prepare_review(asset, selected, configs, title, caption, secret):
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


def dispatch_review(draft, clip, store, *, data_dir):
    # Production uses the same persistent database as the private YouTube flow.
    tiktok_request_id = None

    def record_tiktok_request(request_id):
        nonlocal tiktok_request_id
        tiktok_request_id = request_id
        store.record_upload_request(_upload_key(draft, "tiktok"), request_id)

    calls = destinations(draft, clip, None, approved_web_review=True, data_dir=data_dir,
                         tiktok_initialized=record_tiktok_request)
    results = {}
    for platform, call in calls.items():
        key = _upload_key(draft, platform)
        previous = store.claim_upload(key)
        if previous is not None:
            saved_id = previous.get("video_id")
            results[platform] = {"state": "already_sent" if saved_id else "check_provider",
                                 "id": saved_id or previous.get("request_id")}
            continue
        try:
            remote_id = call()
        except (ValueError, OSError, RuntimeError):
            # The remote may have accepted this request. Keep the claim across restarts.
            results[platform] = {"state": "check_provider",
                                 "id": tiktok_request_id if platform == "tiktok" else None}
            continue
        store.complete_upload(key, remote_id)
        results[platform] = {"state": "inbox_draft" if platform == "tiktok" else "sent",
                             "id": remote_id, "mode": MODES[platform]}
    return results
