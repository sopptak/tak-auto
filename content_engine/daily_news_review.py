"""Persistent, approval-only daily news videos prepared by the cloud workflow."""

from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
import json
from zoneinfo import ZoneInfo

from .media_assets import ASSET_ID_PATTERN, MediaAssetError, MediaAssetStore
from .postgres_document_store import DocumentStoreError, PostgresDocumentStore

KST = ZoneInfo("Asia/Seoul")
MAX_VIDEO_BYTES = 12 * 1024 * 1024
RETENTION_DAYS = 7
METADATA_COLUMNS = "day, asset_id, article_count, content_sha256, created_at, octet_length(video)"


class DailyNewsReviewStore(PostgresDocumentStore):
    def today(self, day):
        with self._connection() as connection:
            row = connection.execute(
                f"select {METADATA_COLUMNS} from tak_auto_private.daily_news_review where day = %s", (day,),
            ).fetchone()
        return self._metadata(row) if row else None

    def save(self, day, article_count, video):
        digest = sha256(video).hexdigest()
        asset_id = sha256(f"daily-news-review:{day}:{digest}".encode()).hexdigest()[:32]
        with self._connection() as connection:
            cursor = connection.execute(
                """insert into tak_auto_private.daily_news_review (day, asset_id, article_count, content_sha256, video)
                   values (%s, %s, %s, %s, %s) on conflict (day) do nothing""",
                (day, asset_id, article_count, digest, video),
            )
            reused = not cursor.rowcount
            row = connection.execute(
                f"select {METADATA_COLUMNS} from tak_auto_private.daily_news_review where day = %s", (day,),
            ).fetchone()
            connection.execute(
                "delete from tak_auto_private.daily_news_review where day < %s",
                (day - timedelta(days=RETENTION_DAYS - 1),),
            )
        return {**self._metadata(row), "reused": reused}

    def load_media(self, asset_id):
        with self._connection() as connection:
            row = connection.execute(
                f"select {METADATA_COLUMNS}, video from tak_auto_private.daily_news_review where asset_id = %s",
                (asset_id,),
            ).fetchone()
        return (self._metadata(row[:6]), row[6]) if row else None

    @staticmethod
    def _metadata(row):
        day, asset_id, count, digest, created_at, size = row
        return {
            "date": day.isoformat(), "asset_id": asset_id, "article_count": count,
            "filename": f"daily-news-{day.isoformat()}.mp4", "size_bytes": size,
            "created_at": created_at.isoformat(), "sha256": digest, "sha256_source": "upload",
            "title": f"오늘의 1분뉴스 | {day.isoformat()}",
            "caption": f"{day.month}월 {day.day}일 주요 뉴스 {count}건을 한 편으로 정리했습니다.",
        }


class DailyNewsMediaAssets(MediaAssetStore):
    def __init__(self, *args, daily_store, **kwargs):
        super().__init__(*args, **kwargs)
        self.daily_store = daily_store

    def get_asset(self, asset_id):
        try:
            return super().get_asset(asset_id)
        except MediaAssetError:
            if not ASSET_ID_PATTERN.fullmatch(str(asset_id or "")):
                raise
            try:
                store = self.daily_store()
                stored = store.load_media(asset_id) if store else None
            except DocumentStoreError:
                raise MediaAssetError("클라우드에서 준비 영상을 불러올 수 없습니다.") from None
            if stored is None:
                raise
        manifest, video = stored
        return self.restore_stream(BytesIO(video), manifest)[0]


def prepare_scheduled_news(stream, length, store, *, now=None):
    if not 12 < length <= MAX_VIDEO_BYTES + 1024:
        raise ValueError("Invalid prepared video size.")
    line = stream.readline(min(length, 1024))
    if not line.endswith(b"\n"):
        raise ValueError("Missing news metadata.")
    metadata = json.loads(line)
    day = (now or datetime.now(KST)).astimezone(KST).date()
    if not isinstance(metadata, dict) or metadata.get("date") != day.isoformat():
        raise ValueError("The digest date must match the current date in Korea.")
    count = metadata.get("article_count")
    if type(count) is not int or not 5 <= count <= 10:
        raise ValueError("A digest must contain 5–10 articles.")
    remaining = length - len(line)
    if not 12 <= remaining <= MAX_VIDEO_BYTES:
        raise ValueError("Invalid prepared MP4 size.")
    video = stream.read(remaining)
    if len(video) != remaining or video[4:8] != b"ftyp":
        raise ValueError("Invalid or incomplete MP4.")
    result = store.save(day, count, video)
    return {key: result[key] for key in ("date", "asset_id", "article_count", "reused")} | {"status": "review_ready"}
