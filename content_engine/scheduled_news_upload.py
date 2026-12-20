"""Authenticate the dedicated GitHub scheduler without moving the YouTube credentials."""
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import jwt

from .youtube_publisher import YouTubeClient
from .youtube_shorts_workflow import MAX_VIDEO_BYTES, daily_news_upload_key, shorts_description_with_blog, verified_upload_channel
from scripts.run_daily_news_shorts import upload_one

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "tak-auto-daily-news-private"
REVIEW_AUDIENCE = "tak-auto-daily-news-review"
WORKFLOW = "sopptak/tak-auto/.github/workflows/daily-private-news-shorts.yml@refs/heads/main"
KST = ZoneInfo("Asia/Seoul")
FIRST_UPLOAD_DAY = "2026-12-21"
OPERATING_CHANNEL = "공인중개사 *합격중개사*"
KEYS = jwt.PyJWKClient(ISSUER + "/.well-known/jwks", timeout=8)


def authorize_workflow(header, *, audience=AUDIENCE):
    prefix, _, token = header.partition(" ")
    if prefix.lower() != "bearer" or not token or len(token) > 12000:
        return False
    try:
        key = KEYS.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=audience, issuer=ISSUER,
                            options={"require": ["exp", "iat", "nbf"]})
    except jwt.PyJWTError:
        return False
    return (claims.get("repository") == "sopptak/tak-auto"
            and claims.get("ref") == "refs/heads/main"
            and claims.get("workflow_ref") == WORKFLOW
            and claims.get("event_name") in {"schedule", "workflow_dispatch"})


def upload_scheduled_news(stream, length, vault, client_id, client_secret, *, now=None):
    if not 12 < length <= MAX_VIDEO_BYTES + 8192:
        raise ValueError("Invalid upload size.")
    line = stream.readline(min(length, 8192))
    if not line.endswith(b"\n"):
        raise ValueError("Missing news metadata.")
    data = json.loads(line)
    day = (now or datetime.now(KST)).astimezone(KST).date().isoformat()
    if not isinstance(data, dict) or data.get("date") != day:
        raise ValueError("The digest date must match the current date in Korea.")
    prior_video_check = day == "2026-12-20" and data.get("verify_previous") is True
    if day < FIRST_UPLOAD_DAY and not prior_video_check:
        raise ValueError("The first scheduled upload date has not arrived.")
    description = data.get("description", "")
    if not isinstance(description, str) or any(char in description for char in "<>"):
        raise ValueError("Invalid YouTube description.")
    description = shorts_description_with_blog(description)
    if len(description.encode()) > 5000:
        raise ValueError("Description exceeds 5000 bytes.")
    channel = verified_upload_channel(vault)
    client = YouTubeClient(client_id=client_id, client_secret=client_secret,
                           refresh_token=channel["refresh_token"])
    profile = client.get_channel_profile()
    if profile.channel_id != channel["account_id"] or profile.title.strip() != OPERATING_CHANNEL:
        raise ValueError("The connected account is not the operating channel.")
    if prior_video_check:
        prior = client.get_video_status("_MFuW-5Xj1A")
        if not prior.found or prior.privacy_status != "private" or not prior.title.startswith(day):
            raise ValueError("The previously uploaded verification video could not be confirmed.")
        return {"date": day, "video_id": prior.video_id, "visibility": "private", "reused": True}
    with TemporaryDirectory(prefix="tak-scheduled-news-") as scratch:
        path = Path(scratch) / "daily-news.mp4"
        remaining = length - len(line)
        header = stream.read(12)
        if len(header) != 12 or header[4:8] != b"ftyp" or remaining > MAX_VIDEO_BYTES:
            raise ValueError("Invalid MP4.")
        with path.open("wb") as output:
            output.write(header)
            remaining -= len(header)
            while remaining > 0:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("Incomplete MP4.")
                output.write(chunk)
                remaining -= len(chunk)
        title = f"오늘의 1분뉴스 | {day}"
        key = daily_news_upload_key(profile.channel_id, title, now=now)
        result = upload_one(None, key, client, path, title, description, shared_store=vault.store)
    return {"date": day, **result}
