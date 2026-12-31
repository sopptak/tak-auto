"""Language-isolated private episode rendering. No publication or public artifacts."""
import base64
from hashlib import sha256
import json
import re

import jwt

from .longform_media import TOTAL_LIMIT, script_hash
from .postgres_document_store import PostgresDocumentStore
from .scheduled_news_upload import ISSUER, KEYS

AUDIENCE = "tak-auto-longform-international"
REF = "refs/heads/codex/phase1-ui-simplification"
WORKFLOW = "sopptak/tak-auto/.github/workflows/longform-international-render.yml@" + REF
LANGS = {
    "ja": ("ja-JP-KeitaNeural", 1800, 3600, 30 * 1024 * 1024),
    "zh_TW": ("zh-TW-YunJheNeural", 1800, 3600, 30 * 1024 * 1024),
    "en": ("en-US-GuyNeural", 600, 900, 14 * 1024 * 1024),
    "es": ("es-MX-JorgeNeural", 600, 900, 14 * 1024 * 1024),
    "hi": ("Kokoro-82M-hm_omega", 600, 900, 14 * 1024 * 1024),
    "id": ('id-ID-ArdiNeural', 600, 900, 14680064),
    "pt": ('pt-BR-AntonioNeural', 600, 900, 14680064),
    "de": ('de-DE-ConradNeural', 600, 900, 14680064),
    "bn": ('bn-BD-PradeepNeural', 600, 900, 14680064),
    "vi": ('vi-VN-NamMinhNeural', 600, 900, 14680064),
    "fr": ('fr-FR-HenriNeural', 600, 900, 14680064),
    "ta": ('ta-IN-ValluvarNeural', 600, 900, 14680064),
    "ar": ("ar-SA-HamedNeural", 600, 900, 14 * 1024 * 1024),
    "th": ("th-TH-NiwatNeural", 600, 900, 14 * 1024 * 1024),
}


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


def read_upload(stream, length, language):
    if language not in LANGS:
        raise ValueError("Invalid language")
    voice, minimum, maximum, budget = LANGS[language]
    if not 12 < length <= budget + 16000:
        raise ValueError("Invalid upload length")
    line = stream.readline(min(length, 16000))
    if not line.endswith(b"\n"):
        raise ValueError("Invalid metadata")
    m = json.loads(line)
    if (not isinstance(m, dict) or m.get("language") != language
            or any(type(m.get(k)) is not int or not 1 <= m[k] <= 100000 for k in ("episode", "revision"))
            or type(m.get("duration_seconds")) is not int or not minimum <= m["duration_seconds"] <= maximum
            or not all(isinstance(m.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", m[k]) for k in ("sha256", "script_sha256"))
            or not isinstance(m.get("chapters"), str) or len(m["chapters"]) > 8000
            or m.get("voice") != voice or m.get("decode_check") != "pass"):
        raise ValueError("Invalid metadata")
    size = length - len(line)
    if not 12 <= size <= budget:
        raise ValueError("Invalid MP4 size")
    video = stream.read(size)
    if len(video) != size or video[4:8] != b"ftyp" or sha256(video).hexdigest() != m["sha256"]:
        raise ValueError("Incomplete MP4")
    return m, video


def approved_parent(records, episode, revision):
    """Later localized revisions must match the explicitly approved Korean source."""
    return isinstance(records, list) and any(
        isinstance(r, dict) and r.get("episode") == episode
        and (r.get("status") in ("approved", "published") if episode <= 3
             else r.get("status") == "published" and r.get("publish_state") == "published"
             and r.get("publish_channel_id") == "UCkiolKmHO1q-jhuq4YNhdCg")
        and (episode == 1 or r.get("revision") == revision)
        for r in records)


class InternationalStore(PostgresDocumentStore):
    def pending(self, language):
        if language not in LANGS:
            raise ValueError("Invalid language")
        if language in {"zh_TW", "pt", "ta"}:
            return {"status":"no_pending"}
        with self._connection() as conn:
            row = conn.execute("""SELECT i.episode,i.revision,i.title,i.script,i.logo_b64
              FROM tak_auto_private.longform_international i
              WHERE i.language=%s AND i.status='pending' AND i.video IS NULL
                AND NOT EXISTS (SELECT 1 FROM tak_auto_private.longform_international p
                    WHERE p.language=i.language AND p.episode=i.episode AND p.status IN ('review_ready','published'))
                AND EXISTS (SELECT 1 FROM tak_auto_private.content_documents d
                    CROSS JOIN LATERAL jsonb_array_elements(d.payload) e
                    WHERE d.key='longform_review' AND e->>'episode'=i.episode::text
                    AND e->>'status' IN ('approved','published')
                    AND (i.episode<=3 OR (e->>'status'='published' AND e->>'publish_state'='published'
                        AND e->>'publish_channel_id'='UCkiolKmHO1q-jhuq4YNhdCg'))
                    AND (i.episode=1 OR e->>'revision'=i.revision::text))
              ORDER BY i.episode,i.revision LIMIT 1""", (language,)).fetchone()
            if row:
                total = conn.execute("""SELECT
                    (SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_videos)
                    + (SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_international)""").fetchone()[0]
                if total + LANGS[language][3] > TOTAL_LIMIT:
                    return {"status":"storage_limit"}
        if not row:
            return {"status":"no_pending"}
        episode, revision, title, script, logo = row
        image = base64.b64decode(logo, validate=True)
        if len(image) > 90000 or image[:8] != b"\x89PNG\r\n\x1a\n":
            raise ValueError("Invalid logo")
        return {"status":"render_pending", "language":language, "episode":episode,
                "revision":revision, "title":title, "script":script,
                "script_sha256":script_hash(script), "logo_b64":logo}

    def save(self, m, video):
        language = m["language"]
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '60s'")
            conn.execute("SET LOCAL lock_timeout = '30s'")
            # Same parent-document row lock used by the existing Korean renderer.
            # This serializes combined-budget checks across both renderers.
            parent = conn.execute("SELECT payload FROM tak_auto_private.content_documents WHERE key='longform_review' FOR UPDATE").fetchone()
            if not parent:
                return {"status":"storage_unavailable"}
            if language in {"zh_TW","pt","ta"} or not approved_parent(parent[0], m["episode"], m["revision"]):
                return {"status":"approval_required"}
            if conn.execute("""SELECT 1 FROM tak_auto_private.longform_international
                WHERE language=%s AND episode=%s AND status IN ('review_ready','published')""",
                (language,m["episode"])).fetchone():
                return {"status":"stale"}
            row = conn.execute("""SELECT script,status,duration_seconds,video IS NULL
                FROM tak_auto_private.longform_international WHERE language=%s AND episode=%s AND revision=%s
                FOR UPDATE""", (language,m["episode"],m["revision"])).fetchone()
            if not row or row[1] != "pending" or row[2] != 0 or not row[3] or script_hash(row[0]) != m["script_sha256"]:
                return {"status":"stale"}
            total=conn.execute("""SELECT
                (SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_videos)
                + (SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_international)""").fetchone()[0]
            if total + len(video) > TOTAL_LIMIT:
                return {"status":"storage_limit"}
            changed=conn.execute("""UPDATE tak_auto_private.longform_international
                SET status='review_ready',duration_seconds=%s,sha256=%s,voice=%s,chapters=%s,video=%s,updated_at=now()
                WHERE language=%s AND episode=%s AND revision=%s AND status='pending' AND video IS NULL
                RETURNING episode""", (m["duration_seconds"],m["sha256"],m["voice"],m["chapters"],video,
                                        language,m["episode"],m["revision"])).fetchone()
            if not changed:
                return {"status":"stale"}
        return {"status":"review_ready","language":language,"episode":m["episode"],
                "revision":m["revision"],"duration_seconds":m["duration_seconds"]}

    def list_items(self):
        with self._connection() as conn:
            return conn.execute("""SELECT language,episode,revision,title,status,duration_seconds,
              coalesce(octet_length(video),0) FROM tak_auto_private.longform_international
              ORDER BY episode,language,revision DESC""").fetchall()

    def dashboard_snapshot(self):
        """Return only display metadata and byte totals, never transcripts or media."""
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '15s'")
            ko = conn.execute("""SELECT 'ko',(e->>'episode')::int,(e->>'revision')::int,
                e->>'title',e->>'status',coalesce((e->>'duration_seconds')::int,0),
                coalesce(octet_length(v.video),0),e->>'published_url'
                FROM tak_auto_private.content_documents d
                CROSS JOIN LATERAL jsonb_array_elements(d.payload) e
                LEFT JOIN tak_auto_private.longform_videos v
                ON v.episode=(e->>'episode')::int AND v.revision=(e->>'revision')::int
                WHERE d.key='longform_review' ORDER BY (e->>'episode')::int DESC""").fetchall()
            intl = conn.execute("""SELECT DISTINCT ON (language,episode) language,episode,revision,title,status,
                duration_seconds,coalesce(octet_length(video),0),published_url
                FROM tak_auto_private.longform_international
                ORDER BY language,episode,(status='published') DESC,revision DESC""").fetchall()
            total = conn.execute("""SELECT
                (SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_videos)
                + (SELECT coalesce(sum(octet_length(video)),0) FROM tak_auto_private.longform_international)""").fetchone()[0]
        names=("language","episode","revision","title","status","duration","bytes","published_url")
        return [dict(zip(names,r)) for r in [*ko,*intl]], int(total)

    def size(self, language, episode, revision):
        with self._connection() as conn:
            row=conn.execute("""SELECT octet_length(video) FROM tak_auto_private.longform_international
                WHERE language=%s AND episode=%s AND revision=%s AND status IN ('review_ready','published')""",
                (language,episode,revision)).fetchone()
        return row[0] if row else None

    def read_range(self, language, episode, revision, start, length):
        with self._connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '30s'")
            row=conn.execute("""SELECT substring(video from %s for %s) FROM tak_auto_private.longform_international
                WHERE language=%s AND episode=%s AND revision=%s AND status IN ('review_ready','published')""",
                (start+1,length,language,episode,revision)).fetchone()
        return row[0] if row else None
