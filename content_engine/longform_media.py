"""Private longform renderer authorization and durable review assets."""
import base64
from hashlib import sha256
import json
import re

import jwt

from .postgres_document_store import PostgresDocumentStore
from .longform_review import valid_duration
from .scheduled_news_upload import ISSUER, KEYS

AUDIENCE = "tak-auto-longform-review"
REF = "refs/heads/codex/phase1-ui-simplification"
WORKFLOW = "sopptak/tak-auto/.github/workflows/longform-render.yml@" + REF
PUBLIC_URL = "https://tak-auto-trend-factory.onrender.com"
MAX_VIDEO = 48 * 1024 * 1024
TOTAL_LIMIT = 384 * 1024 * 1024
MAX_HEADER = 512 * 1024


def authorize(header):
    prefix, _, token = header.partition(" ")
    if prefix.lower() != "bearer" or not token or len(token) > 12000:
        return False
    try:
        key = KEYS.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=AUDIENCE,
                            issuer=ISSUER, options={"require": ["exp", "iat", "nbf"]})
    except jwt.PyJWTError:
        return False
    return (claims.get("repository") == "sopptak/tak-auto" and claims.get("ref") == REF
            and claims.get("workflow_ref") == WORKFLOW and claims.get("event_name") == "push")


def script_hash(script):
    return sha256(script.encode("utf-8")).hexdigest()


def pending(records):
    for item in sorted(records, key=lambda r: r["episode"]):
        if item["status"] == "pending" and not item["video_url"] and not item["duration_seconds"]:
            if item["episode"] > 3 and not all(any(r["episode"] == ep and r["status"] == "published"
                                                   for r in records) for ep in range(1, item["episode"])):
                continue
            return {"status": "render_pending", **{k: item[k] for k in ("episode", "revision", "title", "script")},
                    "cover_lines": item.get("cover_lines", []), "format": item.get("format", "long"),
                    "script_sha256": script_hash(item["script"])}
    return {"status": "no_pending"}


def read_upload(stream, length):
    if not 12 < length <= MAX_VIDEO + MAX_HEADER:
        raise ValueError("Invalid upload length")
    line = stream.readline(min(length, MAX_HEADER))
    if not line.endswith(b"\n"):
        raise ValueError("Invalid upload metadata")
    m = json.loads(line)
    if (not isinstance(m, dict) or any(type(m.get(k)) is not int or m[k] < 1 for k in ("episode", "revision"))
            or not valid_duration(m["episode"], m.get("duration_seconds"))
            or not all(isinstance(m.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", m[k]) for k in ("sha256", "script_sha256"))
            or not isinstance(m.get("chapters"), str) or len(m["chapters"]) > 8000
            or m.get("voice") != "ko-KR-InJoonNeural" or m.get("decode_check") != "pass"):
        raise ValueError("Invalid video metadata")
    size = length - len(line)
    if not 12 <= size <= MAX_VIDEO:
        raise ValueError("Invalid MP4 size")
    video = stream.read(size)
    if len(video) != size or video[4:8] != b"ftyp" or sha256(video).hexdigest() != m["sha256"]:
        raise ValueError("Incomplete or corrupt MP4")
    if m["episode"] >= 4:
        from io import BytesIO
        from PIL import Image
        if not isinstance(m.get("cover_b64"), str) or not m["cover_b64"]:
            raise ValueError("Missing cover")
        cover = base64.b64decode(m["cover_b64"], validate=True)
        try:
            with Image.open(BytesIO(cover)) as image:
                if image.format != "JPEG" or image.size != (1280, 720):
                    raise ValueError("Invalid cover")
                image.load()
        except OSError:
            raise ValueError("Invalid cover") from None
    return m, video


def update_record(records, m):
    """Never overwrite a changed, approved, or already-rendered revision."""
    item = next((r for r in records if r["episode"] == m["episode"]), None)
    if (not item or item["status"] != "pending" or item["revision"] != m["revision"]
            or item["video_url"] or item["duration_seconds"] or script_hash(item["script"]) != m["script_sha256"]):
        return None
    url = f"{PUBLIC_URL}/longform-review/video/{m['episode']}/{m['revision']}"
    qa = item.get("qa", "") + "\n\n1080p MP4; Korean male voice; no background music; full decode passed. Human listening and editorial review still required."
    updated = {**item, "duration_seconds": m["duration_seconds"], "video_url": url,
               "chapters": m["chapters"], "qa": qa[-8000:]}
    return [updated if r is item else r for r in records]


class LongformMediaStore(PostgresDocumentStore):
    def save(self, m, video):
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '60s'")
            row = conn.execute("SELECT payload FROM tak_auto_private.content_documents WHERE key='longform_review' FOR UPDATE").fetchone()
            records = row[0] if row else []
            updated = update_record(records, m)
            if updated is None:
                return {"status": "stale"}
            total = conn.execute("SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_videos").fetchone()[0]
            # The international renderer shares the same parent document row lock.
            # Keep the combined private storage ceiling without changing Korean media.
            if conn.execute("SELECT to_regclass('tak_auto_private.longform_international')").fetchone()[0]:
                total += conn.execute("SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_international").fetchone()[0]
            if total + len(video) > TOTAL_LIMIT:
                return {"status": "storage_limit"}
            if m["episode"] >= 4:
                from .longform_publish import thumbnail_key
                item = next(r for r in updated if r["episode"] == m["episode"])
                url = f"{PUBLIC_URL}/longform-review/thumbnail/{m['episode']}/{m['revision']}"
                item["thumbnail_url"] = url
                cover = base64.b64decode(m["cover_b64"], validate=True)
                payload = {"source_url": url, "image_b64": m["cover_b64"], "sha256": sha256(cover).hexdigest()}
                conn.execute("""INSERT INTO tak_auto_private.youtube_shorts_state(key,payload)
                              VALUES (%s,%s::jsonb)""",
                             (thumbnail_key(m["episode"], m["revision"]), json.dumps(payload)))
            conn.execute("""INSERT INTO tak_auto_private.longform_videos(episode, revision, sha256, video)
                            VALUES (%s,%s,%s,%s)""", (m["episode"], m["revision"], m["sha256"], video))
            conn.execute("UPDATE tak_auto_private.content_documents SET payload=%s::jsonb,updated_at=now() WHERE key='longform_review'",
                         (json.dumps(updated, ensure_ascii=False),))
        return {"status": "review_ready", "episode": m["episode"], "revision": m["revision"], "duration_seconds": m["duration_seconds"]}

    def size(self, episode, revision):
        with self._connection() as conn:
            row = conn.execute("SELECT octet_length(video) FROM tak_auto_private.longform_videos WHERE episode=%s AND revision=%s", (episode, revision)).fetchone()
        return row[0] if row else None

    def read_range(self, episode, revision, start, length):
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '30s'")
            row = conn.execute("SELECT substring(video from %s for %s) FROM tak_auto_private.longform_videos WHERE episode=%s AND revision=%s", (start + 1, length, episode, revision)).fetchone()
        return row[0] if row else None


def byte_range(header, size):
    if not header:
        return 0, size - 1, False
    match = re.fullmatch(r"bytes=(\d{0,12})-(\d{0,12})", header)
    if not match or not any(match.groups()):
        raise ValueError("Invalid range")
    a, b = match.groups()
    if not a:
        if int(b) == 0:
            raise ValueError("Invalid suffix")
        return max(0, size - int(b)), size - 1, True
    start, end = int(a), min(int(b), size - 1) if b else size - 1
    if not 0 <= start <= end < size:
        raise ValueError("Invalid range")
    return start, end, True
