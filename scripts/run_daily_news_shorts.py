#!/usr/bin/env python3
"""Collect a Korean daily digest, render Shorts, and optionally upload privately."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime, timedelta
import itertools
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import mkdtemp
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_engine.shorts_renderer import ShortsRenderError
from content_engine.youtube_publisher import YouTubeAPIError, YouTubeClient, YouTubeConfigurationError
from content_engine.postgres_document_store import DocumentStoreError
from content_engine.social_oauth import SocialOAuthError
from content_engine.youtube_shorts_workflow import (
    YouTubeChannelVault, YouTubeWorkflowStore, shorts_description_with_blog, verified_upload_channel,
)
from scripts.render_daily_news_digest import render_brief
from tak_scout.rss import ScoutRssError, fetch_rss, parse_rss_items

KST = ZoneInfo("Asia/Seoul")
FEEDS = (
    ("연합뉴스", "https://www.yna.co.kr/rss/news.xml"),
    ("SBS", "https://news.sbs.co.kr/news/SectionRssFeed.do?sectionId=01"),
    ("경향신문", "https://www.khan.co.kr/rss/rssdata/total_news.xml"),
    ("연합뉴스 경제", "https://www.yna.co.kr/rss/economy.xml"),
)


def collect_brief(now, count):
    batches = []
    used_urls = set()
    used_topics = []
    weather_selected = False
    for name, url in FEEDS:
        try:
            batches.append(parse_rss_items(fetch_rss(url, timeout=12), name, "news"))
        except ScoutRssError:
            print(f"피드 읽기 실패: {name}", file=sys.stderr)

    entries = []
    for batch in itertools.zip_longest(*batches):
        for item in batch:
            if item is None:
                continue
            try:
                published = datetime.fromisoformat(item.published_at)
            except ValueError:
                continue
            if published.tzinfo is None or not now - timedelta(days=2) <= published <= now:
                continue
            source = urlsplit(item.source_url)
            canonical = source._replace(query="", fragment="").geturl()
            title = item.title.strip()
            topic = set(re.findall(r"[가-힣A-Za-z0-9]{2,}", title.lower()))
            if (source.scheme != "https" or source.hostname not in
                {"www.yna.co.kr", "news.sbs.co.kr", "www.khan.co.kr"} or canonical in used_urls
                or not topic or any(len(topic & prior) / min(len(topic), len(prior)) >= .6 for prior in used_topics)):
                continue
            lead = re.sub(r"^\([^)]{1,40}\)\s*[^=]{1,28}\s*=\s*", "", item.summary).strip()
            sentence = re.search(r"^(.+?(?<![.])[.!?])(?:\s|$)", lead)
            summary = sentence.group(1) if sentence else ""
            if (len(title) > 70 or not 16 <= len(summary) <= 80 or len(title) + len(summary) > 110
                or len(set(summary.split()) - set(title.split())) < 3 or any(c in title+summary for c in "<>")):
                continue
            # SBS article identifiers are part of the query string.
            if source.hostname == "news.sbs.co.kr":
                canonical = source._replace(fragment="").geturl()
                if canonical in used_urls:
                    continue
            weather = bool(re.search(r"흐리|흐리고|날씨|많은 눈|비 또는 눈|눈 날림", title + " " + summary))
            if weather and weather_selected:
                continue
            weather_selected |= weather
            used_urls.add(canonical)
            used_topics.append(topic)
            entries.append({"title": title, "summary": summary, "source_url": canonical,
                            "published": published.astimezone(KST).date().isoformat()})
            if len(entries) == count:
                return {"date": now.date().isoformat(), "entries": entries}
    if len(entries) < 5:
        raise ValueError(f"완결된 요약과 원문 링크를 확보한 기사 {len(entries)}건. 최소 5건 필요합니다.")
    return {"date": now.date().isoformat(), "entries": entries}


def upload_one(db, key, client, path, title, description, *, shared_store=None, privacy_status="private",
               channel_id=""):
    if shared_store is None:
        with db:
            claimed = db.execute("INSERT OR IGNORE INTO uploads(key) VALUES (?)", (key,)).rowcount
            saved_id = db.execute("SELECT video_id FROM uploads WHERE key = ?", (key,)).fetchone()[0]
    else:
        previous = shared_store.claim_upload(key)
        claimed = previous is None
        saved_id = previous.get("video_id") if previous else None
    if not claimed and not saved_id:
        raise ValueError("이 날짜의 업로드 결과가 불확실합니다. 중복을 막기 위해 YouTube Studio에서 먼저 확인하세요.")
    if claimed:
        result = client.upload_short(video_path=path, title=title, description=description, privacy_status=privacy_status)
        saved_id = result.video_id
        if shared_store is None:
            with db:
                db.execute("UPDATE uploads SET video_id = ? WHERE key = ?", (saved_id, key))
        else:
            shared_store.complete_upload(key, saved_id)
    elif privacy_status == "public":
        client.make_video_public(saved_id, channel_id)
    status = client.get_video_status(saved_id)
    if not status.found or status.privacy_status != privacy_status or status.upload_status in {"failed", "rejected", "deleted"}:
        raise ValueError(f"YouTube Studio에서 업로드의 공개 범위를 확인하세요: {saved_id}")
    return {"video_id": saved_id, "visibility": status.privacy_status, "reused": not bool(claimed)}

def upload_client():
    dsn = os.getenv("TAK_AUTO_DATA_DSN") or os.getenv("TAK_AUTO_QUEUE_DSN")
    if not dsn:
        return YouTubeClient.from_environment(), None
    store = YouTubeWorkflowStore(
        dsn, ssl_root_cert=os.getenv("TAK_AUTO_DATA_SSL_ROOT_CERT") or
        os.getenv("TAK_AUTO_QUEUE_SSL_ROOT_CERT") or "system",
    )
    channel = verified_upload_channel(YouTubeChannelVault(store, os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", "")))
    return YouTubeClient(
        client_id=os.getenv("YOUTUBE_OAUTH_CLIENT_ID", "").strip(),
        client_secret=os.getenv("YOUTUBE_OAUTH_CLIENT_SECRET", "").strip(),
        refresh_token=channel["refresh_token"],
    ), store


def run(args):
    client, shared_store = upload_client() if args.upload_private else (None, None)
    account = client.get_channel_profile() if client else None
    if account and account.channel_id != args.channel_id:
        raise ValueError("연결된 유튜브 채널 ID가 요청한 채널과 다릅니다.")
    now = datetime.now(KST)
    if args.upload_private and args.not_before and now.date() < args.not_before:
        raise ValueError("예약 업로드 시작일 전입니다.")
    if args.expected_date and now.date() != args.expected_date:
        raise ValueError("수집 시작일과 요청한 한국 날짜가 다릅니다.")
    directory = args.output_dir.resolve() / now.date().isoformat()
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.output_dir.resolve() / "daily-shorts.sqlite3")) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS briefs(day TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS uploads(key TEXT PRIMARY KEY, video_id TEXT)")
        day = now.date().isoformat()
        def saved_brief():
            return db.execute("SELECT payload FROM briefs WHERE day = ?", (day,)).fetchone()
        row = saved_brief()
        if row is None:
            generated = collect_brief(now, args.count)
            with db:
                db.execute("INSERT OR IGNORE INTO briefs VALUES (?, ?)", (day, json.dumps(generated, ensure_ascii=False)))
            row = saved_brief()
        brief = json.loads(row[0])
        # Work in a unique staging directory so simultaneous runs cannot replace each other's files.
        outputs = Path(mkdtemp(prefix="render-", dir=directory))
        source = outputs / "brief.json"
        source.write_text(row[0], encoding="utf-8")
        videos = render_brief(source, outputs, ffmpeg_path=args.ffmpeg, narrated=not args.silent)
        results = []
        for part, video in enumerate(videos, 1):
            title, _, details = video.with_suffix(".txt").read_text(encoding="utf-8").partition("\n")
            info = {"part": part, "path": str(video)}
            if account:
                key = f"daily-news:{account.channel_id}:{day}:{part}"
                info.update(upload_one(db, key, client, video, title, shorts_description_with_blog(details),
                                       shared_store=shared_store))
            results.append(info)
        return {"date": day, "articles": len(brief["entries"]), "videos": results}


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Set TAK_AUTO_NEWS_VOICE=ko-KR-InJoonNeural with edge-tts 7.4.0 installed for online Korean narration.",
    )
    parser.add_argument("--output-dir", type=Path, required=True, help="Keep this directory across runs for deduplication.")
    parser.add_argument("--count", type=int, choices=range(5, 11), default=5)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--silent", action="store_true", help="Render without Windows Korean narration.")
    parser.add_argument("--upload-private", action="store_true")
    parser.add_argument("--channel-id", help="Expected OAuth channel ID for a private upload.")
    parser.add_argument("--not-before", type=date.fromisoformat, help="Earliest upload day in Korea.")
    parser.add_argument("--expected-date", type=date.fromisoformat)
    args = parser.parse_args()
    if args.upload_private and not args.channel_id:
        parser.error("--upload-private requires --channel-id")
    try:
        print(json.dumps(run(args), ensure_ascii=False))
    except (ValueError, OSError, sqlite3.Error, ShortsRenderError, YouTubeAPIError,
            YouTubeConfigurationError, DocumentStoreError, SocialOAuthError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
