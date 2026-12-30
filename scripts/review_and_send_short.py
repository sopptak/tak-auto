#!/usr/bin/env python3
"""Review one video and explicitly approve it for the selected social accounts."""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
from html import escape
import json
import os
from pathlib import Path
from shutil import copyfile
import sqlite3
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_engine.media_assets import MediaAssetStore
from content_engine.social_oauth import TOKEN_FILE_NAME
from content_engine.social_oauth_storage import open_social_token_vault
from content_engine.tiktok_publisher import TikTokClient
from content_engine.trend_publishers import _publish_instagram_reel, _threads_client
from content_engine.youtube_publisher import WAITING_PROCESSING
from content_engine.youtube_shorts_workflow import daily_news_upload_key, shorts_description_with_blog
from scripts.run_daily_news_shorts import upload_client, upload_one

MODES = {"youtube": "비공개", "threads": "계정 공개 범위로 영상 게시",
         "instagram": "계정 공개 범위로 릴스 게시", "tiktok": "받은편지함 초안 · 설명 입력과 최종 게시는 TikTok 앱에서"}
META_TARGETS = {"threads", "instagram"}
MAX_THREADS_CAPTION = 500
MAX_COMMON_CAPTION = 2200


def digest(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def print_review(path, destinations, title, caption, asset_id, *, threads_caption=None):
    if path.suffix.lower() != ".mp4" or not 12 <= path.stat().st_size <= 100 * 1024 * 1024:
        raise ValueError("검토할 MP4는 100MB 이하여야 합니다.")
    with path.open("rb") as handle:
        if handle.read(12)[4:8] != b"ftyp":
            raise ValueError("MP4 헤더를 확인할 수 없습니다.")
    if not title.strip() or len(title) > 100:
        raise ValueError("제목을 1~100자로 입력하세요.")
    if len(caption) > MAX_COMMON_CAPTION:
        raise ValueError(f"소개글과 해시태그는 {MAX_COMMON_CAPTION:,}자 이하로 입력하세요.")
    threads_text = caption if threads_caption is None else threads_caption
    if "threads" in destinations and len(threads_text) > MAX_THREADS_CAPTION:
        raise ValueError(f"Threads 소개글은 {MAX_THREADS_CAPTION}자까지입니다. 글을 줄이거나 Threads 선택을 해제하세요.")
    if any(char in title + caption + threads_text for char in "<>"):
        raise ValueError("제목과 설명에서 꺾쇠를 빼 주세요.")
    review = {"video": str(path.resolve()), "sha256": digest(path), "targets": destinations,
              "title": title, "caption": caption, "asset_id": asset_id}
    if "threads" in destinations and threads_caption is not None:
        review["threads_caption"] = threads_caption
    return review


def write_review(manifest, path):
    raw = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    code = sha256(raw).hexdigest()
    path.write_bytes(raw)
    rows = "".join(
        f"<li><b>{escape(platform)}</b> · {escape(account)} · {escape(MODES[platform])}</li>"
        for platform, account in manifest["targets"].items()
    )
    uri = Path(manifest["video"]).as_uri()
    path.with_suffix(".html").write_text(
        '<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        '<title>쇼츠 게시 전 확인</title><style>body{max-width:44rem;margin:2rem auto;padding:0 1rem;'
        'font:1rem/1.6 system-ui}video{max-height:60vh;max-width:100%}code{overflow-wrap:anywhere}</style>'
        f'<h1>{escape(manifest["title"])}</h1><video controls src="{escape(uri, quote=True)}"></video>'
        f'<ul>{rows}</ul><p>{escape(manifest["caption"]).replace(chr(10), "<br>")}</p>'
        f'<p>확인 코드 <code>{code}</code></p></html>', encoding="utf-8",
    )
    print(f"검토 페이지: {path.with_suffix('.html')}\n확인 코드: {code}")


def linked(platform, scope, expected_account, *, data_dir=None):
    directory = data_dir or Path(os.getenv("TAK_AUTO_DATA_DIR", str(ROOT / "data")))
    vault = open_social_token_vault(directory / TOKEN_FILE_NAME, os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))
    row = vault.get(platform) or {}
    if (str(row.get("account_id", "")) != expected_account or not row.get("access_token")
            or scope not in str(row.get("granted_scopes", "")).replace(",", " ").split()):
        raise ValueError(f"{platform} 연결 계정과 OAuth 권한을 확인하세요.")
    return row


def apply_youtube_cover(client, video_id, cover_bytes):
    """Shorts accepts a custom thumbnail only after processing succeeds."""
    try:
        status = client.wait_for_processing(video_id, attempts=6, interval_seconds=5)
        if not status.found or status.upload_status in {"failed", "rejected", "deleted"}:
            return "needs_check"
        if status.processing_status == WAITING_PROCESSING:
            return "processing"
        if status.processing_status != "succeeded":
            return "needs_check"
        client.set_thumbnail(video_id, cover_bytes)
    except (ValueError, OSError, RuntimeError):
        return "needs_check"
    return "applied"


def destinations(manifest, clip, db, *, approved_web_review=False, data_dir=None, tiktok_initialized=None,
                 public=False):
    targets = manifest["targets"]
    caption = manifest["caption"]
    calls = {}
    cover_id = manifest.get("cover_id", "")
    cover_store = None
    cover_bytes = None
    if cover_id and ("youtube" in targets or "instagram" in targets):
        cover_store = MediaAssetStore(
            data_dir or Path(os.getenv("TAK_AUTO_DATA_DIR", str(ROOT / "data"))),
            os.getenv("TAK_AUTO_MEDIA_SIGNING_KEY", ""), os.getenv("TAK_AUTO_PUBLIC_URL", ""),
            allow_private_without_key=True,
        )
        cover_asset_id = manifest.get("cover_asset_id", manifest["asset_id"])
        cover_bytes = cover_store.cover_bytes(cover_asset_id, cover_id)
    if META_TARGETS & targets.keys():
        if not approved_web_review and os.getenv("TAK_AUTO_PUBLISHING_ENABLED", "").lower() != "true":
            raise ValueError("Threads·Instagram 게시 스위치가 꺼져 있습니다.")
        store = MediaAssetStore(data_dir or Path(os.getenv("TAK_AUTO_DATA_DIR", str(ROOT / "data"))),
                                os.getenv("TAK_AUTO_MEDIA_SIGNING_KEY", ""), os.getenv("TAK_AUTO_PUBLIC_URL", ""))
        asset = store.get_asset(manifest["asset_id"] or "")
        if digest(asset.path) != manifest["sha256"]:
            raise ValueError("등록된 영상과 검토한 영상이 다릅니다.")
        url = store.signed_url(asset.asset_id, ttl_seconds=1800)
        if "threads" in targets:
            threads = _threads_client(data_dir=data_dir)
            if threads.get_profile().id != targets["threads"]:
                raise ValueError("Threads 연결 계정이 검토한 계정과 다릅니다.")
            calls["threads"] = lambda: threads.publish_video(
                video_url=url, caption=manifest.get("threads_caption", caption),
            ).id
        if "instagram" in targets:
            linked("instagram_reels", "instagram_business_content_publish", targets["instagram"], data_dir=data_dir)
            payload = {"video_url": url, "caption": caption}
            if cover_store:
                payload["cover_url"] = cover_store.signed_url(cover_asset_id, cover_id=cover_id, ttl_seconds=1800)

            def send_instagram(*, container_id="", on_container=None):
                remote_id = _publish_instagram_reel(payload, data_dir=data_dir, container_id=container_id,
                                                  on_container=on_container, defer=approved_web_review,
                                                  expected_account=targets["instagram"])
                if remote_id is None:
                    return None
                return (remote_id, "applied") if cover_id else remote_id

            calls["instagram"] = send_instagram
    if "tiktok" in targets:
        direct = manifest.get("tiktok_direct")
        if direct and direct.get("buffer"):
            from content_engine.buffer_tiktok import connection

            if not approved_web_review or direct.get("privacy_level") != "PUBLIC_TO_EVERYONE":
                raise ValueError("TikTok 전체 공개를 승인해 주세요.")
            client, channel = connection(data_dir)
            if not client or channel != manifest["accounts"]["tiktok"]["buffer"]:
                raise ValueError("Buffer의 TikTok 연결이 변경됐습니다.")
            calls["tiktok"] = lambda on_initialized: client.publish(
                clip, channel, manifest.get("tiktok_caption", caption or manifest["title"]),
                ai=direct["is_aigc"], on_initialized=on_initialized,
                publish_at=manifest.get("publish_at", ""),
            )
        elif direct:
            row = linked("tiktok", "video.publish", targets["tiktok"], data_dir=data_dir)
            tiktok = TikTokClient(access_token=row["access_token"], open_id=targets["tiktok"])
            if not approved_web_review or not direct.get("privacy_level"):
                raise ValueError("TikTok 직접 게시에는 대시보드 승인이 필요합니다.")
            calls["tiktok"] = lambda on_initialized: tiktok.publish_video(
                video_path=clip, title=caption or manifest["title"], privacy_level=direct["privacy_level"],
                disable_comment="comment" not in direct["enabled"], disable_duet="duet" not in direct["enabled"],
                disable_stitch="stitch" not in direct["enabled"], is_aigc=direct["is_aigc"],
                reviewed_creator=direct, on_initialized=on_initialized,
            )
        else:
            row = linked("tiktok", "video.upload", targets["tiktok"], data_dir=data_dir)
            tiktok = TikTokClient(access_token=row["access_token"], open_id=targets["tiktok"])
            calls["tiktok"] = lambda: tiktok.send_video_draft(clip, on_initialized=tiktok_initialized)
    if "youtube" in targets:
        youtube, shared = upload_client()
        account = youtube.get_channel_profile()
        if account.channel_id != targets["youtube"]:
            raise ValueError("YouTube 연결 채널이 검토한 채널과 다릅니다.")
        source = manifest.get("source_sha256", manifest["sha256"])
        key = f"fanout-youtube:{account.channel_id}:{source}"
        if manifest.get("mode") != "daily_public":
            key = daily_news_upload_key(account.channel_id, manifest["title"]) or key
        def send_youtube(existing_video_id=None):
            if existing_video_id is not None:
                video_id = youtube.make_video_public(existing_video_id, account.channel_id)
            else:
                publish_at = manifest.get("publish_at", "")
                video_id = upload_one(
                    db, key, youtube, clip, manifest["title"], shorts_description_with_blog(caption),
                    shared_store=shared, privacy_status="public" if public and not publish_at else "private",
                    channel_id=account.channel_id, publish_at=publish_at,
                )["video_id"]
            if cover_bytes is None:
                return video_id
            return video_id, apply_youtube_cover(youtube, video_id, cover_bytes)

        calls["youtube"] = send_youtube
    return calls


def send_approved(path, code, state):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != code:
        raise ValueError("검토 파일이 변경되었거나 확인 코드가 다릅니다.")
    manifest = json.loads(raw)
    if not manifest["targets"] or manifest["targets"].keys() - MODES.keys():
        raise ValueError("게시 대상을 확인하세요.")
    with TemporaryDirectory(prefix="tak-approved-short-") as temporary, closing(sqlite3.connect(state)) as db:
        clip = Path(temporary) / "approved.mp4"
        copyfile(manifest["video"], clip)
        if digest(clip) != manifest["sha256"]:
            raise ValueError("검토 이후 영상 파일이 변경되었습니다.")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS fanout(key TEXT PRIMARY KEY, remote_id TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS uploads(key TEXT PRIMARY KEY, video_id TEXT)")
        calls = destinations(manifest, clip, db)
        results = {}
        for platform, call in calls.items():
            key = f"{platform}:{manifest['targets'][platform]}:{manifest['sha256']}"
            with db:
                fresh = db.execute("INSERT OR IGNORE INTO fanout(key) VALUES (?)", (key,)).rowcount
                previous = db.execute("SELECT remote_id FROM fanout WHERE key = ?", (key,)).fetchone()[0]
            if not fresh:
                results[platform] = {"state": "already_sent" if previous else "needs_reconciliation", "id": previous}
                continue
            try:
                remote_id = call()
            except (ValueError, OSError, RuntimeError) as error:
                results[platform] = {"state": "needs_reconciliation", "error": type(error).__name__}
                continue
            with db:
                db.execute("UPDATE fanout SET remote_id = ? WHERE key = ?", (remote_id, key))
            results[platform] = {"state": "inbox_draft" if platform == "tiktok" else "posted",
                                 "id": remote_id, "mode": MODES[platform]}
        return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("review")
    preview.add_argument("--video", required=True, type=Path)
    preview.add_argument("--title", required=True)
    preview.add_argument("--caption", default="")
    preview.add_argument("--to", action="append", required=True, help="Destination platform=approved account ID")
    preview.add_argument("--asset-id", help="Existing Media Asset ID for Threads or Instagram.")
    preview.add_argument("--review-file", type=Path, required=True)
    approve = commands.add_parser("send")
    approve.add_argument("--review-file", type=Path, required=True)
    approve.add_argument("--approve", required=True, help="Code shown on the review page.")
    approve.add_argument("--state", type=Path, required=True, help="Reuse the same SQLite history across sends.")
    args = parser.parse_args()
    try:
        if args.command == "review":
            items = [entry.split("=", 1) for entry in args.to]
            targets = dict(items)
            if targets.keys() - MODES.keys() or len(items) != len(targets) or not all(targets.values()):
                raise ValueError("플랫폼마다 검토할 수신 계정 ID를 하나씩 입력하세요.")
            write_review(print_review(args.video, targets, args.title, args.caption, args.asset_id), args.review_file)
            return 0
        results = send_approved(args.review_file, args.approve, args.state)
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return int(any(item["state"] == "needs_reconciliation" for item in results.values()))
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
