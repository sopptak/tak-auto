#!/usr/bin/env python3
"""Local web MVP: discover current trends with Perplexity and preview traffic content."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import ipaddress
from http.cookies import SimpleCookie
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, quote, urlparse, unquote
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from blog_importer.models import utc_now
from content_engine import web_login
from content_engine.generator import generate_content_bundle
from tak_scout.blog_material import blog_feeds, blog_relevance
from tak_scout.collector import collect_all, dedupe_candidates
from tak_scout.trend_scoring import rank_trend_candidates
from content_engine.media_assets import MAX_COVER_BYTES, MediaAssetError, MediaAssetStore, is_public_https_origin
from content_engine.news_digest_shorts import NewsDigestPlanError, build_news_digest_storyboard
from content_engine.operator_policies import PAGES as POLICY_PAGES, POLICY_LINKS, policy_page
from content_engine.publishing_connections import (
    VERIFY_PLATFORMS, connection_dashboard, publishing_connection_statuses,
    verify_publishing_connection,
)
from content_engine.postgres_draft_store import PostgresDraftStore
from content_engine.postgres_queue_store import open_publishing_queue, queue_backend
from content_engine.postgres_document_store import DocumentStoreError, PostgresDocumentStore
from content_engine import longform_review, longform_publish, longform_international_publish
from content_engine.daily_news_review import DailyNewsMediaAssets, DailyNewsReviewStore
from content_engine.social_oauth_storage import open_social_token_vault
from content_engine.publishing_queue import QueueError, QueueStoreError, queue_dashboard
from content_engine.publishing_queue_audit import audit_queue_file, audit_queue_snapshot, queue_audit_page
from content_engine.performance_insight import load_insights, STATUS_ACCEPTED
from content_engine.social_oauth import (
    FLOW_TTL_SECONDS, OAuthFlowRegistry, OAuthTokenVault, PROVIDERS, SocialOAuthClient,
    SocialOAuthError, build_callback_error_page, callback_uri, facebook_page_selection_page, setup_status,
)
from content_engine.youtube_publisher import YouTubeAPIError, YouTubeClient
from content_engine.youtube_shorts_workflow import (
    MAX_VIDEO_BYTES, SHORTS_BLOG_FOOTER, SHORTS_BLOG_URL, YouTubeChannelVault, YouTubeWorkflowStore,
    shorts_description_with_blog, sign_review, upload_reviewed_video, verified_upload_channel, verify_review,
)
from scripts.run_publishing_queue import start_scheduler
from tak_brain.models import KnowledgeRecord
from tak_scout.perplexity_research import PerplexityResearchProvider
from tak_scout.perplexity_material_search import MaterialSearchError, distinct_articles, find_material, is_article_link, same_article
from tak_scout.trend_discovery import TrendDiscovery, TrendItem, discover_trends

KST = ZoneInfo("Asia/Seoul")
STATE_MUTATION_LOCK = threading.RLock()
_JSON_REPLACE_LOCK = threading.Lock()
_AI_PROVIDER_ACTION_LOCK = threading.Lock()
_AI_PROVIDER_ACTION_IN_FLIGHT = False
def _has_persistent_mount(path: Path) -> bool:
    """Check the configured data directory itself, which matches Render mountPath."""
    return os.path.ismount(path.expanduser().absolute())

def _resolve_writable_data_dir(configured: Path) -> tuple[Path, bool]:
    """Use the configured data directory when writable; otherwise use ephemeral /tmp."""
    fallback = Path(tempfile.gettempdir()) / "tak-auto-data"
    is_render = bool(os.getenv("RENDER_SERVICE_ID") or os.getenv("RENDER_GIT_COMMIT"))
    # On Render, a writable directory is not proof that the Persistent Disk mounted.
    candidates = [(configured, False)] if not is_render or _has_persistent_mount(configured) else []
    if fallback != configured or not candidates:
        candidates.append((fallback, True))
    for candidate, is_fallback in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(prefix=".tak-auto-write-test-", dir=candidate, delete=True):
                pass
            return candidate, is_fallback
        except OSError:
            continue
    # Preserve the original configured path so the first write returns a clear error.
    return configured, False


CONFIGURED_DATA_DIR = Path(os.getenv("TAK_AUTO_DATA_DIR", str(ROOT / "data"))).expanduser()
DATA_DIR, USING_EPHEMERAL_STORAGE = _resolve_writable_data_dir(CONFIGURED_DATA_DIR)
TREND_PATH = DATA_DIR / "tak_auto_live_trends.json"
PREVIEW_PATH = DATA_DIR / "tak_auto_content_previews.json"
APPROVAL_ARCHIVE_PATH = DATA_DIR / "tak_auto_approval_archive.json"
LONGFORM_REVIEW_PATH = DATA_DIR / "tak_auto_longform_review.json"
INSIGHTS_PATH = DATA_DIR / "tak_performance_insights.json"
QUEUE_PATH = DATA_DIR / "tak_auto_publishing_queue.json"
CONNECTION_CHECKS_PATH = DATA_DIR / "publishing_connection_checks.json"
OAUTH_TOKENS_PATH = DATA_DIR / "social_oauth_tokens.enc"
MEDIA_ASSETS_DIR = DATA_DIR / "media_assets"
MEDIA_ASSETS_PATH = DATA_DIR / "tak_auto_media_assets.json"
OAUTH_FLOW_REGISTRY = OAuthFlowRegistry()
_PENDING_FACEBOOK_CHOICES: dict[str, dict[str, object]] = {}
_PENDING_FACEBOOK_CHOICES_LOCK = threading.Lock()
MAX_PENDING_FACEBOOK_CHOICES = 100


def _store_pending_facebook_choices(
    choices: list[dict[str, object]],
    scopes: str,
    *,
    now: datetime | None = None,
) -> str:
    """Atomically prune expired selections and enforce the pending-choice cap."""
    created_at = now or datetime.now(timezone.utc)
    with _PENDING_FACEBOOK_CHOICES_LOCK:
        for key, value in list(_PENDING_FACEBOOK_CHOICES.items()):
            try:
                pending_at = datetime.fromisoformat(str(value.get("created_at", "")))
                if created_at - pending_at > timedelta(seconds=FLOW_TTL_SECONDS):
                    _PENDING_FACEBOOK_CHOICES.pop(key, None)
            except (TypeError, ValueError):
                _PENDING_FACEBOOK_CHOICES.pop(key, None)
        if len(_PENDING_FACEBOOK_CHOICES) >= MAX_PENDING_FACEBOOK_CHOICES:
            raise SocialOAuthError("페이지 선택이 너무 많이 대기 중입니다. 잠시 후 다시 시도하세요.")
        selection_id = secrets.token_urlsafe(32)
        _PENDING_FACEBOOK_CHOICES[selection_id] = {
            "choices": choices,
            "scopes": scopes,
            "created_at": created_at.isoformat(),
        }
        return selection_id


def _consume_pending_facebook_choices(selection_id: str) -> dict[str, object] | None:
    """Remove a selection atomically so simultaneous submissions remain single-use."""
    with _PENDING_FACEBOOK_CHOICES_LOCK:
        return _PENDING_FACEBOOK_CHOICES.pop(selection_id, None)


def _basic_auth_valid(header: str, username: str, password: str) -> bool:
    """Constant-time Basic Auth check; never logs credentials."""
    if not username.strip() or not password.strip() or not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    supplied_user, separator, supplied_password = decoded.partition(":")
    return bool(separator) and _credentials_match(supplied_user, supplied_password, username, password)


def _credentials_match(supplied_user, supplied_password, username, password):
    # compare_digest requires bytes for non-ASCII values. Compare both fields
    # without ever placing credentials in errors or logs.
    user_matches = hmac.compare_digest(supplied_user.encode("utf-8"), username.encode("utf-8"))
    password_matches = hmac.compare_digest(supplied_password.encode("utf-8"), password.encode("utf-8"))
    return bool(username.strip() and password.strip()) and user_matches and password_matches


def _origin_key(value: str, *, allow_root_path: bool = False) -> tuple[str, str, int] | None:
    """Normalize an HTTP origin, including default ports, without accepting URL paths."""
    try:
        parsed = urlparse(value)
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not hostname or parsed.username or parsed.password:
        return None
    if parsed.path not in ({"", "/"} if allow_root_path else {""}) or parsed.params or parsed.query or parsed.fragment:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, hostname, port


def _same_origin(
    origin: str,
    host: str,
    forwarded_proto: str,
    trusted_public_url: str = "",
) -> bool:
    """Reject cross-origin form submissions, including behind HTTPS proxies."""
    if not origin or not host:
        return False
    supplied_origin = _origin_key(origin)
    if supplied_origin is None:
        return False

    # The configured public URL is authoritative behind a reverse proxy: the
    # proxy may rewrite Host or append a default port before this handler sees it.
    configured_origin = _origin_key(trusted_public_url, allow_root_path=True) if trusted_public_url.strip() else None
    if configured_origin is not None and supplied_origin == configured_origin:
        return True

    try:
        request_host = urlparse(f"//{host}")
        request_hostname = (request_host.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    is_loopback = request_hostname == "localhost"
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(request_hostname).is_loopback
        except ValueError:
            pass
    # Local preview is served over plain HTTP; some browser bridges still attach
    # an HTTPS forwarded-proto header. Restrict this exception to loopback hosts.
    expected_scheme = "http" if is_loopback else (forwarded_proto or "https").split(",")[0].strip().lower()
    expected_origin = _origin_key(f"{expected_scheme}://{host}")
    # Render and other reverse proxies may expose the browser-facing hostname
    # through Host even when the configured canonical URL differs (for example
    # during a domain alias transition). Accept that request origin as a second
    # same-origin proof; arbitrary cross-origin values still fail this check.
    return expected_origin is not None and supplied_origin == expected_origin


def _read_json(path: Path, default):
    document_key = _content_document_key(path)
    data_backend = os.getenv("TAK_AUTO_DATA_BACKEND", "file").strip().lower()
    if document_key and data_backend == "postgres":
        return _document_store(os.environ).read(document_key, default)
    if document_key and data_backend != "file":
        raise DocumentStoreError("지원하지 않는 클라우드 원고 저장 방식입니다.")
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _content_document_key(path: Path) -> str | None:
    resolved = path.resolve()
    if resolved == TREND_PATH.resolve():
        return "trends"
    if resolved == PREVIEW_PATH.resolve():
        return "previews"
    if resolved == APPROVAL_ARCHIVE_PATH.resolve():
        return "approval_archive"
    if resolved == LONGFORM_REVIEW_PATH.resolve():
        return "longform_review"
    return None


def _document_store(environ=None) -> PostgresDocumentStore:
    values = os.environ if environ is None else environ
    return PostgresDocumentStore(
        values.get("TAK_AUTO_DATA_DSN", "") or values.get("TAK_AUTO_QUEUE_DSN", ""),
        ssl_root_cert=values.get("TAK_AUTO_DATA_SSL_ROOT_CERT", "").strip()
        or values.get("TAK_AUTO_QUEUE_SSL_ROOT_CERT", "").strip() or "system",
    )


_MAX_PREVIEW_BACKUP_BYTES = 16 * 1024 * 1024


def _parse_preview_backup(original: str) -> list[dict]:
    try:
        previews = json.loads(original)
    except (ValueError, RecursionError):
        raise ValueError("초안 백업의 JSON을 확인할 수 없습니다.") from None
    if not isinstance(previews, list) or not all(isinstance(preview, dict) for preview in previews):
        raise ValueError("초안 백업 파일의 형식이 올바르지 않습니다.")
    return previews


def _read_preview_backup(path: Path, *, validate_json: bool = True) -> str:
    with _JSON_REPLACE_LOCK, path.open("rb") as source:
        raw = source.read(_MAX_PREVIEW_BACKUP_BYTES + 1)
    if len(raw) > _MAX_PREVIEW_BACKUP_BYTES:
        raise ValueError("초안 백업이 16MiB 제한을 초과했습니다.")
    try:
        original = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("초안 백업 파일은 UTF-8이어야 합니다.") from None
    if validate_json:
        _parse_preview_backup(original)
    return original


def _encode_drafts(previews: list[dict]) -> str:
    try:
        snapshot = json.dumps(previews, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        size = len(snapshot.encode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("초안을 UTF-8 JSON으로 저장할 수 없습니다.") from None
    if size > _MAX_PREVIEW_BACKUP_BYTES:
        raise ValueError("초안 저장이 16MiB 제한을 초과했습니다.")
    return snapshot


def _validate_draft_restore(original: str) -> list[dict]:
    previews = _parse_preview_backup(original)
    if not previews or any(
        not isinstance(preview.get("keyword"), str) or not preview["keyword"].strip()
        or not isinstance(preview.get("blog"), dict) for preview in previews
    ):
        raise ValueError("복구할 콘텐츠 초안이 올바르지 않습니다.")
    _encode_drafts(previews)
    try:
        _page({}, previews, connection_checks={})
    except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError, RecursionError):
        raise ValueError("화면에 표시할 수 없는 초안이 백업에 포함되어 있습니다.") from None
    return previews


def _merge_draft_backups(current: list[dict], imported: list[dict]) -> tuple[list[dict], int]:
    """Preserve distinct drafts; remove only equivalent structured JSON content."""
    merged = list(current)
    known = {_draft_fingerprint(row) for row in current}
    added = 0
    for row in imported:
        fingerprint = _draft_fingerprint(row)
        if fingerprint in known:
            continue
        merged.append(row)
        known.add(fingerprint)
        added += 1
    _encode_drafts(merged)
    return merged, added


def _draft_fingerprint(preview: dict) -> str:
    normalized = json.dumps(preview, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _postgres_drafts(environ=None):
    values = os.environ if environ is None else environ
    backend = values.get("TAK_AUTO_DRAFT_BACKEND", "file").strip().lower()
    if backend == "file":
        return None
    if backend != "postgres":
        raise QueueStoreError("지원하지 않는 초안 저장 방식입니다.")
    return PostgresDraftStore(
        values.get("TAK_AUTO_QUEUE_DSN", ""),
        values.get("TAK_AUTO_QUEUE_SSL_ROOT_CERT", "").strip() or "system",
    )


def _load_drafts(store):
    if store is None:
        return None, _read_json(PREVIEW_PATH, [])
    revision, snapshot = store.read()
    try:
        return revision, _parse_preview_backup(snapshot)
    except ValueError as error:
        raise QueueStoreError(str(error)) from None


def _save_drafts(store, revision, previews):
    if store is None:
        _write_json(PREVIEW_PATH, previews)
        return
    store.write(revision, _encode_drafts(previews))


def _parse_content_length(value: object) -> int:
    """Parse an HTTP Content-Length without accepting signs or oversized integers."""
    raw = str("0" if value is None else value).strip()
    if not raw or not raw.isascii() or not raw.isdecimal():
        raise ValueError("Content-Length가 올바르지 않습니다.")
    digits = raw.lstrip("0") or "0"
    # Any ten-digit decimal length exceeds both supported request-body limits.
    # Bound conversion work as well, even if a malformed header is unusually long.
    if len(digits) > 9:
        raise OverflowError("Content-Length가 허용 범위를 초과했습니다.")
    return int(digits)


def _request_body_content_length(headers) -> int:
    """Reject ambiguous HTTP body framing before reading a request body."""
    if headers.get_all("Transfer-Encoding", []):
        raise ValueError("Transfer-Encoding 요청 본문은 지원하지 않습니다.")
    content_lengths = headers.get_all("Content-Length", [])
    if len(content_lengths) > 1:
        raise ValueError("Content-Length 헤더는 한 번만 지정해야 합니다.")
    return _parse_content_length(content_lengths[0] if content_lengths else None)


def _read_utf8_request_body(stream, length: int) -> str:
    """Read exactly the declared number of request bytes and decode them as UTF-8."""
    body = stream.read(length)
    if len(body) != length:
        raise ValueError("요청 본문이 Content-Length와 일치하지 않습니다.")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("요청 본문은 UTF-8이어야 합니다.") from error


def _write_json(path: Path, payload) -> None:
    """Durably replace a JSON file using a unique same-directory temporary file."""
    document_key = _content_document_key(path)
    data_backend = os.getenv("TAK_AUTO_DATA_BACKEND", "file").strip().lower()
    if document_key and data_backend == "postgres":
        _document_store(os.environ).write(document_key, payload)
        return
    if document_key and data_backend != "file":
        raise DocumentStoreError("지원하지 않는 클라우드 원고 저장 방식입니다.")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f".{path.name}.",
            suffix=".tmp", dir=path.parent, delete=False,
        ) as temporary:
            temporary_name = temporary.name
            temporary.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        try:
            os.chmod(temporary_name, 0o600)
        except OSError:
            pass
        # Windows can transiently reject overlapping replacements of the same
        # destination. Serialize the commit step while still allowing callers
        # to prepare unique temporary files concurrently.
        with _JSON_REPLACE_LOCK:
            for attempt in range(6):
                try:
                    os.replace(temporary_name, path)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 5:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        temporary_name = None
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        if temporary_name:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def _read_connection_checks() -> dict:
    try:
        checks = _read_json(CONNECTION_CHECKS_PATH, {})
    except (OSError, json.JSONDecodeError):
        return {}
    return checks if isinstance(checks, dict) else {}


def _oauth_vault() -> OAuthTokenVault:
    return open_social_token_vault(OAUTH_TOKENS_PATH, os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))


def _media_asset_store() -> MediaAssetStore:
    return DailyNewsMediaAssets(
        DATA_DIR,
        os.getenv("TAK_AUTO_MEDIA_SIGNING_KEY", ""),
        os.getenv("TAK_AUTO_PUBLIC_URL", ""),
        allow_private_without_key=True,
        daily_store=_daily_news_review_store,
    )


def _daily_news_review_store():
    dsn = os.getenv("TAK_AUTO_DATA_DSN") or os.getenv("TAK_AUTO_QUEUE_DSN", "")
    if not dsn:
        return None
    return DailyNewsReviewStore(
        dsn, ssl_root_cert=os.getenv("TAK_AUTO_DATA_SSL_ROOT_CERT") or os.getenv("TAK_AUTO_QUEUE_SSL_ROOT_CERT") or "system",
    )


def _today_news_review():
    try:
        store = _daily_news_review_store()
        return store.today(datetime.now(KST).date()) if store else None
    except DocumentStoreError:
        return None


def _list_media_assets() -> list:
    try:
        return _media_asset_store().list_assets()
    except MediaAssetError:
        return []


def _read_oauth_connections(environ=None) -> tuple[dict[str, dict[str, str]], str]:
    values = os.environ if environ is None else environ
    encryption_key = str(values.get("TAK_AUTO_OAUTH_ENCRYPTION_KEY", "")).strip()
    if not encryption_key:
        return {}, ""
    try:
        if environ is None:
            vault = _oauth_vault()
        else:
            data_dir = Path(values.get("TAK_AUTO_DATA_DIR", str(DATA_DIR)))
            vault = open_social_token_vault(data_dir / "social_oauth_tokens.enc", encryption_key, environ=values)
        return vault.public_connections(), ""
    except SocialOAuthError as error:
        return {}, str(error)


def _oauth_setup_statuses(storage_error: str = "") -> dict[str, dict[str, object]]:
    statuses = {platform: setup_status(platform) for platform in PROVIDERS}
    if storage_error:
        for status in statuses.values():
            status["ready"] = False
            status["missing"] = [*status.get("missing", []), "SNS 암호화 저장소 확인"]
    return statuses


def _cookie_value(header: str, name: str) -> str:
    parsed = SimpleCookie()
    try:
        parsed.load(header)
        morsel = parsed.get(name)
        return morsel.value if morsel else ""
    except Exception:
        return ""


def _oauth_cookie(name: str, value: str, *, secure: bool, clear: bool = False) -> str:
    age = 0 if clear else FLOW_TTL_SECONDS
    return f"{name}={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax" + ("; Secure" if secure else "")


def _oauth_cookie_is_secure(platform: str) -> bool:
    """Derive Secure from the registered HTTPS callback, not a client header."""
    try:
        return urlparse(callback_uri(platform)).scheme == "https"
    except SocialOAuthError:
        return False


def _free_mode(environ=None) -> bool:
    values = os.environ if environ is None else environ
    return str(values.get("TAK_AUTO_FREE_MODE", "")).strip().lower() == "true"


def _paid_research_provider():
    if _free_mode():
        raise ValueError("무료 모드에서는 유료 AI 요청을 사용할 수 없습니다. 직접 자료를 입력해 주세요.")
    return PerplexityResearchProvider.from_environment()


_MAX_SCOUT_PACK_BYTES = 2 * 1024 * 1024
_LOCAL_CSRF_TOKEN = secrets.token_urlsafe(32)


def _loopback_request_host(host: str) -> bool:
    try:
        parsed = urlparse(f"//{host}")
        if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            return False
        _ = parsed.port
        hostname = (parsed.hostname or "").lower().rstrip(".")
        return hostname == "localhost" or ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


_FEW_BLOG_MATERIALS = "조건에 맞는 무료 소재가 적습니다. Perplexity 소재를 이용하세요."


def _select_diverse_scout_candidates(candidates: list, limit: int = 10) -> list:
    """Rank eligible topics before the limit, retaining the existing score for ties."""
    eligible = [item for item in candidates if blog_relevance(item.title, item.summary)]
    ranked = [item for item, _ in rank_trend_candidates(eligible)]
    ranked.sort(key=lambda item: (
        blog_relevance(item.title, item.summary),
        urlparse(item.source_url).hostname not in {"news.google.com", "news.ycombinator.com"},
    ), reverse=True)
    return ranked[:limit]


def _refresh_scout_trends(previous: dict, *, now: datetime | None = None) -> dict:
    current = now or datetime.now(timezone.utc)
    sources = blog_feeds()
    collected, results = collect_all(sources, timeout=12)
    recent = []
    for candidate in dedupe_candidates(collected):
        if len(candidate.summary.strip()) < 12 or not _safe_http_url(candidate.source_url):
            continue
        try:
            published = datetime.fromisoformat(candidate.published_at.replace("Z", "+00:00"))
            if published.tzinfo is not None and timedelta(0) <= current - published <= timedelta(days=7):
                recent.append(candidate)
        except (TypeError, ValueError, OverflowError):
            continue
    selected = [candidate.to_dict() for candidate in _select_diverse_scout_candidates(recent)]
    if not recent:
        raise ValueError("최근 7일의 탁스카우트 후보가 없습니다. RSS 출처 상태를 확인하세요.")
    pack = {"generated_at": current.isoformat(), "candidates": selected}
    report = _scout_trends(json.dumps(pack, ensure_ascii=False), previous)
    report["scout_sources_checked"] = len(results)
    report["scout_sources_succeeded"] = sum(result.error is None for result in results)
    return report


def _scout_trends(raw: str, previous: dict) -> dict:
    try:
        pack = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("탁스카우트 JSON을 읽을 수 없습니다.") from None
    rows = pack.get("candidates") if isinstance(pack, dict) else None
    if not isinstance(rows, list):
        raise ValueError("탁스카우트 일일 후보 JSON의 candidates 목록이 필요합니다.")
    items = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = _safe_http_url(row.get("source_url"))
        title = row.get("title")
        summary = row.get("summary")
        if not url or url in seen or not isinstance(title, str) or not isinstance(summary, str):
            continue
        title, summary = title.strip()[:200], summary.strip()[:1200]
        if not title or len(summary) < 12:
            continue
        if not blog_relevance(title, summary):
            continue
        category = _scout_category_label(row.get("category"))
        seen.add(url)
        items.append({
            "keyword": title, "summary": summary, "source_urls": [url], "key_points": [summary],
            "category": category, "origin": "tak-scout",
            "source_name": str(row.get("source_name") or "수집 피드")[:100],
            "published_at": str(row.get("published_at") or "")[:64],
        })
    items.sort(key=lambda item: blog_relevance(item["keyword"], item["summary"]), reverse=True)
    kept = [item for item in previous.get("trends", []) if item.get("origin") != "tak-scout"]
    generated_at = pack.get("generated_at")
    return {
        **previous, "model": "tak-scout", "researched_at": generated_at[:64] if isinstance(generated_at, str) else "",
        "trends": (items + kept)[:20],
    }


def _scout_comparison(trial: dict) -> str:
    if trial.get("reserved"):
        return '<p class="meta">Perplexity 비교 요청을 접수했습니다. 결과가 확인되기 전에는 중복 검색하지 않습니다.</p>'
    rows, baseline = trial["rows"], trial["baseline"]
    new_count = sum(not any(same_article(row, free) for free in baseline) for row in rows)
    notice = f'<p class="meta">{escape(trial["error"])}</p>' if trial.get("error") else ''

    def list_rows(items):
        return ''.join(
            f'<li><a href="{escape(row["source_urls"][0], quote=True)}" target="_blank" rel="noopener">'
            f'{escape(row["keyword"])}</a> · {escape(row.get("published_at", "")[:10])}</li>'
            for row in items
        )

    return (
        '<details id="perplexity-comparison"><summary>무료 후보와 비교</summary>'
        f'<p>무료 후보 {len(baseline)}개 · Perplexity 후보 {len(rows)}개 · '
        f'무료 목록과 주소·제목이 겹치지 않는 후보 {new_count}개</p>{notice}'
        f'<h3>Perplexity 후보</h3><ol>{list_rows(rows)}</ol><h3>비교한 무료 후보</h3><ol>{list_rows(baseline)}</ol></details>'
    )


def _free_article_baseline(report: dict) -> list[dict]:
    return [
        {"keyword": row["keyword"], "source_urls": urls, "published_at": row.get("published_at", "")}
        for row in report.get("trends", [])
        if row.get("origin") == "tak-scout" and isinstance(row.get("keyword"), str)
        and blog_relevance(row["keyword"], str(row.get("summary") or ""))
        and (urls := _safe_http_urls(row.get("source_urls", [])))
    ]


def _scout_category_label(value: object) -> str:
    """Preserve TAK SCOUT's topic category and translate its known feed labels."""
    raw = str(value or "").strip()[:80]
    labels = {
        "finance": "금융", "tech": "기술", "general": "종합",
        "business": "경제", "science": "과학", "entertainment": "연예",
        "health": "건강", "sports": "스포츠",
    }
    return labels.get(raw.casefold(), raw or "탁스카우트")


def _scout_update_label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return "아직 가져온 기록이 없습니다."
    try:
        updated_at = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if updated_at.tzinfo is None:
            return "가져온 시각을 확인할 수 없습니다."
        local = updated_at.astimezone(KST)
    except (ValueError, OverflowError):
        return "가져온 시각을 확인할 수 없습니다."
    period = "오전" if local.hour < 12 else "오후"
    return f"{local.month}월 {local.day}일 {period} {local.hour % 12 or 12}:{local.minute:02d}에 가져옴"


def _daily_news_summary_rows(report: dict, limit: int = 10) -> list[dict[str, str]]:
    """Build a source-labelled briefing from Scout leads without claiming verification."""
    rows = []
    seen_urls = set()
    for item in report.get("trends", []):
        if not isinstance(item, dict) or item.get("origin") != "tak-scout":
            continue
        sources = _safe_http_urls(item.get("source_urls", []))
        url = sources[0] if sources else ""
        title = str(item.get("keyword") or "").strip()[:200]
        summary = " ".join(str(item.get("summary") or "").split())[:500]
        if not url or url in seen_urls or len(summary) < 12 or not blog_relevance(title, summary):
            continue
        published = str(item.get("published_at") or "")
        rows.append({
            "id": hashlib.sha256(url.encode("utf-8")).hexdigest()[:16],
            "title": title, "summary": summary, "url": url,
            "published": published[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", published[:10]) else "미확인",
        })
        seen_urls.add(url)
        if len(rows) >= limit:
            break
    return rows


def _brief_review_entry(report: dict, form: dict) -> dict[str, str]:
    """Accept a human-reviewed source and summary for a current Scout candidate."""
    candidate_id = form.get("candidate_id", [""])[0]
    candidates = {row["id"]: row for row in _daily_news_summary_rows(report)}
    if candidate_id not in candidates:
        raise ValueError("현재 뉴스 후보를 다시 선택하세요.")
    if form.get("source_checked", [""])[0] != "yes":
        raise ValueError("기사 원문과 발행일을 확인한 뒤 체크해 주세요.")
    title = " ".join(form.get("title", [""])[0].split())
    summary = " ".join(form.get("summary", [""])[0].split())
    source = _safe_http_url(form.get("source_url", [""])[0])
    published = form.get("published", [""])[0].strip()
    if not 8 <= len(title) <= 200 or not 40 <= len(summary) <= 600:
        raise ValueError("제목은 8~200자, 확인한 요약은 40~600자로 작성하세요.")
    if not source or not source.startswith("https://") or (urlparse(source).hostname or "").lower().rstrip(".") in {"news.google.com", "news.ycombinator.com"}:
        raise ValueError("중계 주소 대신 확인한 기사의 HTTPS 원문 주소를 입력하세요.")
    try:
        published_day = datetime.strptime(published, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("기사 원문에 표시된 발행일을 입력하세요.") from None
    today = datetime.now(KST).date()
    if published_day > today or (today - published_day).days > 7:
        raise ValueError("최근 7일 안에 발행된 기사만 오늘의 요약에 포함할 수 있습니다.")
    return {
        "candidate_id": candidate_id, "title": title, "summary": summary,
        "source_url": source, "published": published,
        "reviewed_at": utc_now(),
    }


def _brief_reviewed_entries(report: dict) -> list[dict]:
    brief = report.get("daily_brief") or {}
    entries = (brief.get("entries") or []) if isinstance(brief, dict) else []
    return entries if isinstance(entries, list) else []


def _finalize_brief(report: dict) -> dict:
    entries = _brief_reviewed_entries(report)
    if not 5 <= len(entries) <= 10:
        raise ValueError("확인한 뉴스 5~10개를 저장해야 요약을 확정할 수 있습니다.")
    if len({row.get("source_url") for row in entries}) != len(entries):
        raise ValueError("같은 원문 기사가 중복되었습니다. 중복 항목을 수정하세요.")
    today = datetime.now(KST).date()
    for row in entries:
        try:
            age = (today - datetime.strptime(row["published"], "%Y-%m-%d").date()).days
            review_day = datetime.fromisoformat(row["reviewed_at"].replace("Z", "+00:00")).astimezone(KST).date()
        except (KeyError, TypeError, ValueError):
            raise ValueError("저장된 기사 발행일을 다시 확인하세요.") from None
        if age < 0 or age > 7:
            raise ValueError("발행 후 7일이 지난 기사가 있습니다. 새 후보를 검토하세요.")
        if review_day != today:
            raise ValueError("이전 날짜에 검토한 요약이 있습니다. 오늘 원문을 다시 확인하고 저장하세요.")
    snapshot = [{key: row[key] for key in ("title", "summary", "source_url", "published")}
                for row in entries]
    return {"date": today.isoformat(), "finalized_at": utc_now(), "entries": snapshot}


def _scout_age_warning(item: dict, *, now: datetime | None = None) -> str:
    """Flag Scout items whose publication time cannot establish recent coverage."""
    if item.get("origin") != "tak-scout":
        return ""
    published_at = item.get("published_at")
    if not isinstance(published_at, str) or not published_at.strip():
        return "발행 시각이 없어 최신 소식인지 확인할 수 없습니다."
    try:
        published = datetime.fromisoformat(published_at.strip().replace("Z", "+00:00"))
        if published.tzinfo is None:
            raise ValueError("timezone missing")
        age = (now or datetime.now(timezone.utc)) - published
    except (ValueError, OverflowError):
        return "발행 시각을 확인할 수 없습니다. 원문 날짜를 확인하세요."
    if age < timedelta(0):
        return "발행 시각이 미래입니다. 원문 날짜를 확인하세요."
    if age > timedelta(days=7):
        return "발행 후 7일이 지났습니다. 최신성 확인 후 초안을 만드세요."
    return ""


def _same_preview_topic(existing: dict, incoming: dict) -> bool:
    """Identify a Scout article by source, rather than its potentially shared title."""
    source_bound = {"tak-scout-template", "perplexity-free-paste"}
    existing_source_bound = existing.get("content_model") in source_bound
    incoming_source_bound = incoming.get("content_model") in source_bound
    if existing_source_bound or incoming_source_bound:
        existing_urls = set(_safe_http_urls(existing.get("source_urls") or []))
        incoming_urls = set(_safe_http_urls(incoming.get("source_urls") or []))
        if existing_source_bound and incoming_source_bound:
            if not existing_urls and not incoming_urls and existing.get("content_model") == incoming.get("content_model") == "perplexity-free-paste":
                return bool(existing.get("knowledge_id") and existing["knowledge_id"] == incoming.get("knowledge_id"))
            return bool(existing_urls and existing_urls == incoming_urls)
        # Laptop 1 drafts predate content_model. Match an identical article
        # without conflating separate stories that happen to share a title.
        return bool(existing_urls & incoming_urls and existing.get("keyword") == incoming.get("keyword"))
    return existing.get("keyword") == incoming.get("keyword")


def _blog_finalization_key(preview: dict) -> str:
    blog = preview.get("blog") or {}
    canonical = json.dumps({
        "title": blog.get("title"), "body": blog.get("body"),
        "source_urls": _safe_http_urls(preview.get("source_urls") or []),
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _blog_is_finalized(preview: dict) -> bool:
    record = preview.get("blog_finalization")
    return isinstance(record, dict) and bool(record.get("key")) and hmac.compare_digest(
        str(record["key"]), _blog_finalization_key(preview)
    )


def _has_reviewed_draft(preview: dict) -> bool:
    return bool(preview.get("editorial_history") or preview.get("manual_edited_at")
                or preview.get("blog_finalization"))


_BLOG_HEADING = re.compile(r"^(?:\[본문\]|블로그\s*(?:원고|글|포스트))\s*[:：]?$")
_SHORTS_HEADING = re.compile(r"^\[?(?:60\s*초\s*)?쇼츠\s*(?:대본|스크립트)\]?\s*[:：]?$")
_TITLE_LINE = re.compile(r"^(?:\[제목\]\s*[:：]?|제목\s*[:：])\s*(.*)$")
_MARKDOWN_PREFIX = re.compile(r"^[ \t]*(?:#{1,6}|[-*+])[ \t]+")


def _plain_blog_text(text: str) -> str:
    """Keep hashtag lines, numbered sections and decorative rules intact."""
    text = text.replace("**", "").replace("__", "")
    lines = []
    for line in text.splitlines():
        line = _MARKDOWN_PREFIX.sub("", line).rstrip()
        if re.fullmatch(r"\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-*\s*", line):
            continue
        if line.strip().startswith("|") and line.endswith("|"):
            line = " · ".join(cell.strip() for cell in line.strip().strip("|").split("|"))
        lines.append(line)
    return re.sub(r"\n{4,}", "\n\n\n", "\n".join(lines)).strip()


def _split_pasted_draft(text: str, include_shorts: bool = True) -> tuple[str, str]:
    """Accept plain-text answers and older Markdown section labels."""
    lines = text.splitlines()
    headings = [_plain_blog_text(line) for line in lines]
    if [line for line in headings if line] == ["부적합 소재"]:
        raise ValueError("부적합 소재입니다. 경매·부동산·대출 관련 소재를 선택하세요.")
    starts = [i for i, line in enumerate(headings) if _BLOG_HEADING.fullmatch(line)]
    shorts = [i for i, line in enumerate(headings) if _SHORTS_HEADING.fullmatch(line)]
    if len(starts) > 1 or len(shorts) > 1 or (starts and shorts and shorts[0] < starts[0]):
        raise ValueError("본문과 쇼츠 대본은 각각 한 번만 순서대로 넣으세요.")
    if include_shorts and not shorts:
        raise ValueError("쇼츠도 만들기로 선택했습니다. 답변에 '60초 쇼츠 대본'을 추가하세요.")
    end = shorts[0] if shorts else len(lines)
    start = starts[0] if starts else end
    title = next((i for i, line in enumerate(headings[:start]) if _TITLE_LINE.match(line)), None)
    if title is None and not starts:
        raise ValueError("답변에 [제목]과 [본문]을 넣으세요.")
    blog_start = title if title is not None else start + 1
    blog = "\n".join(lines[blog_start:end]).strip()
    script = "\n".join(lines[end + 1:]).strip() if include_shorts else ""
    return blog, script


def _clean_blog(body: str, title: str = "") -> tuple[str, str]:
    """Separate a labelled title before stripping Markdown from the article."""
    raw = body.strip()
    text = _plain_blog_text(raw)
    lines = text.splitlines()
    explicit = _plain_blog_text(title)
    if title_match := _TITLE_LINE.match(explicit):
        explicit = title_match.group(1).strip()
    match = _TITLE_LINE.match(lines[0]) if lines else None
    if match:
        lines.pop(0)
        extracted = match.group(1).strip()
        while lines and not lines[0].strip():
            lines.pop(0)
        if not extracted and lines and not _BLOG_HEADING.fullmatch(lines[0]):
            extracted = lines.pop(0).strip()
        explicit = explicit or extracted
    elif lines and re.match(r"^[ \t]*#[ \t]+", raw) and not _BLOG_HEADING.fullmatch(lines[0]):
        heading = lines.pop(0).strip()
        explicit = explicit or heading
    text = "\n".join(lines).strip()
    first, _, rest = text.partition("\n")
    if _BLOG_HEADING.fullmatch(first):
        text = rest.strip()
    first, _, rest = text.partition("\n")
    if first and (first == explicit or _TITLE_LINE.match(first)):
        text = rest.strip()
    return explicit, text


def _blog_copy_preview(body: str, target_id: str, author_url: str = "") -> str:
    """Hide the optional author footer while retaining the rest of the draft verbatim."""
    body = _plain_blog_text(body)
    footer = re.search(
        r"(?m)^[ \t]*(?:내 블로그|블로그 링크)[ \t]*[:：][ \t]*(https?://\S+)[ \t]*"
        r"(?=\s*(?:해시태그[ \t]*[:：][^\n]*|#[^\n]+)?\s*\Z)", body,
    )
    if footer:
        author_url = _safe_http_url(footer.group(1)) or author_url
        body = body[:footer.start()].rstrip() + "\n\n" + body[footer.end():].lstrip()
        body = body.strip()
    if not author_url:
        return f'<pre id="{target_id}">{escape(body)}</pre>'
    tag_line = re.search(r"\n+(?:해시태그[ \t]*[:：][ \t]*)?(?:#[^\s#]+[ \t]*)+\Z", body)
    before = body[:tag_line.start()] if tag_line else body
    tags = tag_line.group(0) if tag_line else ""
    link = f'<span data-blog-link hidden>\n\n내 블로그: {escape(author_url)}</span>'
    return f'<pre id="{target_id}">{escape(before)}{link}{escape(tags)}</pre>'


def _blog_copy_choice(target_id: str) -> str:
    return (f'<label class="blog-link-choice"><input type="checkbox" autocomplete="off" '
            f'data-blog-link-choice="{target_id}"> 내 블로그 주소 포함</label>')


def _append_blog_footer(body: str, blog_url: str, keyword: str) -> str:
    """Keep supplied tags on the last line and use title keywords for legacy drafts."""
    footer_line = re.compile(r"^(?:[-*]\s+)?(?:\*\*\s*)?(?P<label>내 블로그|블로그 링크|해시태그|hashtags?)\s*(?:\*\*)?\s*[:：]\s*(?P<value>.*)$", re.IGNORECASE)
    body_lines = []
    suggested_tags = []
    for line in body.splitlines():
        if re.fullmatch(r"(?:#[가-힣A-Za-z0-9_]+[ \t]*)+", line.strip()):
            suggested_tags.extend(re.findall(r"#([가-힣A-Za-z0-9_]{1,40})\b", line))
            continue
        match = footer_line.match(line.strip())
        if match is None:
            body_lines.append(line)
        elif match["label"].casefold() not in {"내 블로그", "블로그 링크"}:
            suggested_tags.extend(re.findall(r"#([가-힣A-Za-z0-9_]{1,40})\b", match["value"]))
    keyword_tags = (word[:40] for word in re.findall(r"[가-힣A-Za-z0-9]+", keyword)
                    if word not in {"그리고", "대한민국", "오늘의", "관련한"})
    tags = list(dict.fromkeys(suggested_tags))[:10]
    if not tags:
        tags = list(dict.fromkeys(keyword_tags))[:5] or ["트렌드"]
    parts = ["\n".join(body_lines).strip()]
    if blog_url:
        parts.append(f"내 블로그: {blog_url}")
    parts.append(" ".join(f"#{tag}" for tag in tags))
    return "\n\n".join(parts)


def _saved_blog_url(previews: list[dict]) -> str:
    for preview in previews:
        url = _safe_http_url(preview.get("author_blog_url"))
        if url and url.startswith("https://"):
            return url
    try:
        legacy = _read_json(DATA_DIR / "tak_auto_preferences.json", {})
    except (OSError, ValueError):
        return ""
    return (_safe_http_url(legacy.get("blog_url")) or "") if isinstance(legacy, dict) else ""





_OFFICIAL_SOURCE_LABEL = r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?(?:확인한[ \t]*)?공식[ \t]*원문[ \t]*URL[ \t]*(?:\*\*)?[:：]"
_SOURCE_LINK_LINE = re.compile(
    r"https?://[^\s<>()\[\]]+|<https?://[^\s<>]+>|\[https?://[^\s\]]+\]"
    r"|(?:\[[^\]]+\])?\(https?://[^\s)]+\)", re.IGNORECASE,
)


def _without_pasted_source(body: str) -> str:
    lines = []
    after_label = False
    for line in body.splitlines():
        if re.match(_OFFICIAL_SOURCE_LABEL, line, re.IGNORECASE):
            after_label = True
            continue
        if _SOURCE_LINK_LINE.fullmatch(line.strip()) or (after_label and not line.strip()):
            continue
        after_label = False
        if not re.match(r"^\s*(?:내 블로그|블로그 링크)\s*[:：]", line):
            line = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", line)
            line = re.sub(r"https?://[^\s<>]+", "", line)
        lines.append(line.rstrip())
    return _plain_blog_text("\n".join(lines))


def _official_source_url_from_answer(text: str) -> str | None:
    """Extract one explicitly labelled HTTPS publisher URL from a pasted answer."""
    lines = re.findall(
        _OFFICIAL_SOURCE_LABEL + r"[ \t]*(.+?)[ \t]*$",
        text, re.MULTILINE | re.IGNORECASE,
    )
    if len(lines) != 1:
        return None
    urls = re.findall(r"https://[^\s<>\]\)\}\"'`]+", lines[0])
    if len(urls) != 1:
        return None
    candidate = urls[0].rstrip(".,;:!?。；，、")
    safe = _safe_http_url(candidate)
    if not safe or not safe.lower().startswith("https://"):
        return None
    host = (urlparse(safe).hostname or "").lower().rstrip(".")
    if host in {"news.google.com", "news.ycombinator.com"}:
        return None
    return safe


_SHORTS_REQUEST = "[60초 쇼츠 대본]\n6개 장면마다 시간, 화면, 자막, 내레이션을 적어 주세요."
_BLOG_SCOPE = (
    "부동산, 법원경매, 공매, 경락대출, 주택담보대출, 전세, 금리, 코픽스, DSR, "
    "세금(취득세·양도세·종부세), 청약, 재개발·재건축, 아파트·빌라 시장 통계와 직접 관련된 뉴스만 다루세요. "
    "연예, 드라마, 스포츠, 해외 가십, 일반 IT 기기 등 무관한 소재는 다른 설명 없이 부적합 소재라고만 답하세요."
)


def _free_perplexity_prompt(item: dict, include_shorts: bool = False, blog_url: str = "") -> str:
    """Prepare a plain-text request for the free Perplexity website."""
    sources = _safe_http_urls(item.get("source_urls", []))
    source = next((url for url in sources if url.startswith("https://")), "")
    title = str(item.get("keyword") or "").strip()[:200]
    if not source or not title:
        return ""
    prompt = (
        "네이버 블로그 탁 지점장의 경매노트(경락대출전문)에 올릴 한국어 원고를 작성하세요.\n"
        f"후보 제목: {title}\n후보 링크: {source}\n\n"
        f"{_BLOG_SCOPE}\n"
        "후보 제목과 링크는 조사 단서일 뿐입니다. 법원·한국은행·통계청·주요 언론의 공식 원문을 찾아 "
        "발표일과 기준일, 수치, 단위, 비교 기간을 확인하세요. 전망과 확정 사실을 구분하고 "
        "확인되지 않은 수치나 추측은 쓰지 마세요. 공식 원문을 확인할 수 없으면 이유만 답하세요.\n"
        "일반 텍스트로만 답하세요. 마크다운, 별표, 샵 제목, 마크다운 표, 링크, 각주를 쓰지 마세요. "
        "샵은 마지막 줄의 해시태그에만 사용하세요. 원문 URL은 원고에 넣지 마세요.\n"
        "본문은 공백 제외 1,100~1,500자입니다. 괄호 속 설명은 실제 내용으로 바꾸세요.\n\n"
        "[제목] (검색 핵심어를 자연스럽게 담은 제목 한 줄)\n"
        "[본문]\n"
        "안녕하세요. 탁지점장의 경매노트입니다.\n"
        "(도입부 2~3문장)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "01. (소제목)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "(확인한 사실을 짧은 문단으로 나누고 2~3문장마다 줄바꿈)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "02. (소제목)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "(핵심 수치는 ▪ 기호로 한 줄씩 정리)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "03. (경매·대출 투자자 시사점)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "(실전 체크포인트 3가지)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "탁지점장의 한줄 정리 & 경락대출 상담 안내\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "(1~2문장 요약)\n"
        "경락잔금대출 문자상담 010-4120-6391\n"
        "(맨 마지막 줄에 관련 해시태그 8~10개를 띄어쓰기로 구분하고 라벨은 생략)"
    )
    if include_shorts:
        prompt += "\n\n" + _SHORTS_REQUEST
    return prompt


def _candidate_check_prompt(item: dict) -> str:
    """Ask for a source check before spending time drafting a scout lead."""
    sources = _safe_http_urls(item.get("source_urls", []))
    source = next((url for url in sources if url.startswith("https://")), "")
    title = str(item.get("keyword", "")).strip()[:200]
    if not source or not title:
        return ""
    return (
        "이 뉴스 후보가 한국어 블로그 주제로 적합한지 먼저 검증해 주세요. 원고는 쓰지 마세요.\n"
        f"후보 제목: {title}\n후보 링크: {source}\n\n"
        f"{_BLOG_SCOPE}\n"
        "공식 언론사 또는 발표 기관의 원문을 찾아 발행 날짜, 확인된 핵심 사실 3개, "
        "한국 독자가 궁금해할 점 2개를 짧게 정리해 주세요. "
        "원문을 찾지 못했거나 사실이 불확실하면 그 이유를 명확히 적고 추천하지 마세요. "
        "후보 링크가 Google News 같은 중계 주소라면 실제 원문 주소를 따로 제시해 주세요.\n"
        "마지막 줄에 '블로그 주제 적합도: 높음/보통/낮음'과 판단 이유를 적어 주세요. "
        "검색량이나 인기도를 측정한 것처럼 표현하지 마세요."
    )


def _manual_trend(form: dict) -> dict:
    keyword = str(form.get("keyword", [""])[0]).strip()
    source = str(form.get("source_url", [""])[0]).strip()
    points = list(dict.fromkeys(
        line.strip() for line in form.get("facts", [""])[0].splitlines() if line.strip()
    ))
    if not keyword or len(keyword) > 200:
        raise ValueError("주제를 1~200자로 입력하세요.")
    if not _safe_http_urls([source]):
        raise ValueError("확인 가능한 HTTP 또는 HTTPS 출처 URL을 입력하세요.")
    if len(points) < 3 or any(len(point) < 12 for point in points) or sum(map(len, points)) > 12000:
        raise ValueError("서로 다른 근거를 3줄 이상, 각 12자 이상 입력하세요. 전체 12,000자 이하입니다.")
    return {
        "keyword": keyword, "summary": points[0], "key_points": points,
        "source_urls": [source], "category": "직접 입력", "why_now": "",
        "audience_question": "", "content_angle": "",
    }


def _health_payload(environ=None, *, local_bind: bool = False) -> dict[str, object]:
    values = os.environ if environ is None else environ
    raw_revision = str(values.get("RENDER_GIT_COMMIT", "")).strip().lower()
    revision = raw_revision[:12] if len(raw_revision) == 40 and all(char in "0123456789abcdef" for char in raw_revision) else None
    perplexity_ready = bool(str(values.get("TAK_SCOUT_PERPLEXITY_API_KEY", "")).strip())
    auth_ready = bool(
        str(values.get("TAK_WEB_USERNAME", "")).strip()
        and str(values.get("TAK_WEB_PASSWORD", "")).strip()
    )
    publishing_enabled = str(values.get("TAK_AUTO_PUBLISHING_ENABLED", "")).strip().lower() == "true"
    publisher_configured = bool(str(values.get("TAK_AUTO_PUBLISHER", "")).strip())
    backend = queue_backend(values)
    queue_ready = backend == "file"
    if backend == "postgres":
        try:
            queue_ready = open_publishing_queue(QUEUE_PATH, values).storage_ready()
        except QueueStoreError:
            pass
    data_backend = str(values.get("TAK_AUTO_DATA_BACKEND", "file")).strip().lower()
    documents_ready = data_backend == "file"
    if data_backend == "postgres":
        try:
            documents_ready = _document_store(values).ready()
        except DocumentStoreError:
            pass
    if data_backend == "postgres":
        storage_mode = "postgres" if documents_ready else "postgres_unavailable"
    elif data_backend == "file":
        storage_mode = "persistent_disk" if not USING_EPHEMERAL_STORAGE else "ephemeral_fallback"
    else:
        storage_mode = "invalid"
    draft_backend = values.get("TAK_AUTO_DRAFT_BACKEND", "file").strip().lower()
    drafts_ready = (
        documents_ready if draft_backend == "file" and data_backend == "postgres"
        else draft_backend == "file" and not USING_EPHEMERAL_STORAGE
    )
    if draft_backend == "postgres":
        try:
            drafts_ready = _postgres_drafts(values).ready()
        except QueueStoreError:
            pass
    storage_persistent = (
        documents_ready and drafts_ready if data_backend == "postgres"
        else not USING_EPHEMERAL_STORAGE and drafts_ready if data_backend == "file"
        else False
    )
    return {
        "status": "ok", "perplexity_configured": perplexity_ready,
        "generation_mode": "free_template" if _free_mode(values) else "perplexity",
        "web_auth_configured": auth_ready, "publishing_enabled": publishing_enabled,
        "publisher_adapter_configured": publisher_configured,
        "storage_persistent": storage_persistent,
        "storage_mode": storage_mode,
        "queue_backend": backend if backend in {"file", "postgres"} else "invalid",
        "queue_ready": queue_ready,
        "documents_ready": documents_ready,
        "draft_backend": draft_backend if draft_backend in {"file", "postgres"} else "invalid",
        "drafts_persistent": drafts_ready,
        "ready": (perplexity_ready or _free_mode(values)) and (auth_ready or local_bind) and storage_persistent and queue_ready
        and (not publishing_enabled or publisher_configured),
        "revision": revision,
    }


def _run_connection_verification(
    platform: str, checks: dict, *, environ=None, now=None,
    oauth_connections: dict[str, dict[str, str]] | None = None,
) -> tuple[dict, str]:
    """Check one supported account and return a safe status-cache update."""
    if platform not in VERIFY_PLATFORMS:
        raise ValueError("현재 API 계정 확인을 지원하지 않는 플랫폼입니다.")
    values = os.environ if environ is None else environ
    current = now or datetime.now(timezone.utc)
    if oauth_connections is None:
        oauth_connections, storage_error = _read_oauth_connections(values)
        if storage_error:
            raise ValueError("SNS 암호화 저장소를 확인할 수 없습니다. 연결 설정을 점검하세요.")
    rows = {
        row["key"]: row
        for row in publishing_connection_statuses(values, oauth_connections=oauth_connections)
    }
    status = rows[platform]
    if status["missing"]:
        raise ValueError("필요한 인증 환경변수를 먼저 설정하세요: " + ", ".join(status["missing"]))
    if status["state"] == "expired":
        raise ValueError("토큰이 만료되어 계정을 확인할 수 없습니다.")
    try:
        profile = verify_publishing_connection(platform, values)
        checks[platform] = {
            "status": "verified", "account_id": profile["account_id"],
            "account_name": profile["account_name"], "checked_at": current.isoformat(),
        }
        message = f"{status['name']} 계정 연결을 확인했습니다: {profile['account_name']}"
    except (ValueError, RuntimeError) as error:
        account_env = {
            "threads": "THREADS_USERNAME", "youtube_shorts": "YOUTUBE_CHANNEL_NAME",
            "tiktok": "TIKTOK_USERNAME", "instagram_reels": "INSTAGRAM_USERNAME",
            "facebook": "FACEBOOK_PAGE_NAME",
        }.get(platform, "")
        checks[platform] = {
            "status": "failed", "account_name": values.get(account_env, "") if account_env else "",
            "message": str(error)[:240], "checked_at": current.isoformat(),
        }
        message = f"{status['name']} 계정 확인 실패: {error}"
    return checks, message


def _select_accepted_strategy_insights(
    insight_ids: list[str], *, path: Path | str = INSIGHTS_PATH, limit: int = 5,
) -> list[dict]:
    """Return only explicitly selected, human-accepted insight summaries.

    Candidate/rejected/unknown IDs are never passed to content generation. The
    caller must submit the IDs in the current /generate form; acceptance alone
    never triggers automatic generation or changes to strategy.
    """
    selected = list(dict.fromkeys(str(value).strip() for value in insight_ids if str(value).strip()))
    if len(selected) > limit:
        raise ValueError(f"성과 인사이트는 한 번에 최대 {limit}개까지 선택할 수 있습니다.")
    by_id = {row.insight_id: row for row in load_insights(path)}
    missing = [value for value in selected if value not in by_id]
    if missing:
        raise ValueError("선택한 성과 인사이트를 찾을 수 없습니다. 화면을 새로고침하세요.")
    unapproved = [value for value in selected if by_id[value].status != STATUS_ACCEPTED]
    if unapproved:
        raise ValueError("사람이 승인한 성과 인사이트만 콘텐츠 생성에 참고할 수 있습니다.")
    result = []
    for value in selected:
        row = by_id[value]
        if row.result == "INSUFFICIENT_SAMPLE":
            raise ValueError("표본 부족 인사이트는 콘텐츠 전략 참고자료로 사용할 수 없습니다.")
        result.append({
            "insight_id": row.insight_id,
            "platform": row.platform,
            "metric": row.metric,
            "insight_type": row.insight_type,
            "result": row.result,
            "observation": row.observation[:500],
            "sample_size": row.sample_size,
        })
    return result


def _build_content_prompt(
    item: dict, trend_report: dict, strategy_insights: list[dict] | None = None,
) -> str:
    sources = item.get("source_urls") or trend_report.get("citations") or []
    facts = {
        "keyword": item.get("keyword"),
        "category": item.get("category"),
        "summary": item.get("summary"),
        "why_now": item.get("why_now"),
        "audience_question": item.get("audience_question"),
        "content_angle": item.get("content_angle"),
        "key_points": item.get("key_points", []),
        "verified_source_urls": sources,
        "research_date": trend_report.get("researched_at"),
        "human_accepted_performance_insights": strategy_insights or [],
    }
    return f"""당신은 한국어 블로그 원고와 쇼츠 대본을 작성하는 콘텐츠 에디터입니다.
아래 Perplexity 트렌드 조사 자료만 사실의 출발점으로 삼아 사람이 검토할 두 가지 초안을 작성하세요.

자료:
{json.dumps(facts, ensure_ascii=False, indent=2)}

작성 원칙:
- 독자의 검색 의도에 직접 답하고, 제목은 구체적이며 과장하지 마세요.
- 확인된 사실, 해석, 전망을 분리하고 불확실한 내용은 단정하지 마세요.
- 자료에 없는 숫자·통계·인용·사례·발언·URL을 만들지 마세요.
- 원문 출처 URL은 위 verified_source_urls만 사용하세요.
- 블로그는 검색 의도에 답하는 충분한 본문(한국어 1,200자 이상 목표), 소제목, 체크포인트, 요약, 자연스러운 다음 행동 CTA를 포함하세요.
- 쇼츠는 약 60초 분량으로 6~8개 장면을 구성하세요. 각 장면은 time, visual, caption, narration을 포함하고 첫 3초 후킹과 마지막 행동 유도를 포함하세요. 세로 9:16(1080x1920) 기준으로 화면 중앙 안전영역에 핵심 피사체와 자막을 배치하고, 자막은 한 화면 최대 2줄·짧은 문장으로 작성하며 화면 가장자리 잘림을 피하도록 visual에 구도를 구체적으로 지시하세요.
- 블로그 본문과 쇼츠 장면에 집중하고, 다른 SNS용 원고는 만들지 마세요.
- human_accepted_performance_insights는 사람이 명시적으로 선택한 과거 성과 관찰입니다. 사실 근거가 아니라 형식·후킹·구성의 참고자료로만 활용하고, 이번 트렌드의 사실처럼 인용하거나 수치·성과를 보장하지 마세요.
- 참고자료와 현재 트렌드가 맞지 않으면 참고자료를 무시하세요. 선택된 관찰을 기계적으로 복제하지 말고 현재 독자 검색 의도에 맞게 변형하세요.
- 결과는 아래 JSON 객체 하나로만 출력하세요. 코드펜스나 설명은 붙이지 마세요.
{{
  "blog": {{"title":"검색형 제목","meta_description":"검색 결과 설명","focus_keyword":"핵심 키워드","body":"Markdown 본문"}},
  "shorts": {{"title":"쇼츠 제목","duration_seconds":60,"hook":"첫 3초 후킹","scenes":[{{"time":"00-05초","visual":"9:16 화면 구도와 안전영역을 포함한 화면 구성","caption":"짧은 자막","narration":"내레이션"}}],"closing_cta":"마지막 행동 유도","youtube_description":"유튜브 설명란 문안","hashtags":["해시태그1","해시태그2"]}}
}}"""


def _parse_content_package(answer: str) -> dict:
    text = answer.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3].strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("콘텐츠 응답에서 JSON 객체를 찾지 못했습니다.")
    try:
        package, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as error:
        raise ValueError("콘텐츠 응답의 JSON 형식이 올바르지 않습니다.") from error
    if not isinstance(package, dict):
        raise ValueError("콘텐츠 패키지는 JSON 객체여야 합니다.")
    blog = package.get("blog")
    shorts = package.get("shorts")
    threads = package.get("threads", [])
    if not isinstance(blog, dict):
        raise ValueError("블로그 원고 구조가 올바르지 않습니다. 다시 생성하세요.")
    for field, label in (("title", "제목"), ("meta_description", "검색 설명"),
                         ("focus_keyword", "핵심 키워드"), ("body", "본문")):
        if not isinstance(blog.get(field), str) or not blog[field].strip():
            raise ValueError(f"블로그 {label}이 비어 있거나 문자열이 아닙니다. 다시 생성하세요.")
    if len(blog["body"].strip()) < 500:
        raise ValueError("블로그 본문이 없거나 500자 미만입니다. 다시 생성하세요.")
    if not isinstance(shorts, dict):
        raise ValueError("쇼츠 원고 구조가 올바르지 않습니다. 다시 생성하세요.")
    for field, label in (("title", "제목"), ("hook", "도입 문장"), ("closing_cta", "마무리 안내"),
                         ("youtube_description", "YouTube 설명란")):
        if not isinstance(shorts.get(field), str) or not shorts[field].strip():
            raise ValueError(f"쇼츠 {label}이 비어 있거나 문자열이 아닙니다. 다시 생성하세요.")
    duration = shorts.get("duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, int) or not 30 <= duration <= 90:
        raise ValueError("쇼츠 길이는 30~90초 사이의 숫자여야 합니다. 다시 생성하세요.")
    scenes = shorts.get("scenes")
    if not isinstance(scenes, list) or not 5 <= len(scenes) <= 8:
        raise ValueError("쇼츠는 5~8개 장면이 필요합니다. 다시 생성하세요.")
    for index, scene in enumerate(scenes, 1):
        if not isinstance(scene, dict):
            raise ValueError(f"쇼츠 {index}번째 장면 구조가 올바르지 않습니다. 다시 생성하세요.")
        for field, label in (("time", "시간"), ("visual", "화면 구성"),
                             ("caption", "자막"), ("narration", "내레이션")):
            if not isinstance(scene.get(field), str) or not scene[field].strip():
                raise ValueError(f"쇼츠 {index}번째 장면의 {label}이 비어 있습니다. 다시 생성하세요.")
    hashtags = shorts.get("hashtags", [])
    if not isinstance(hashtags, list) or any(not isinstance(tag, str) or not tag.strip() for tag in hashtags):
        raise ValueError("쇼츠 해시태그 형식이 올바르지 않습니다. 다시 생성하세요.")
    if not isinstance(threads, list) or len(threads) not in {0, 2}:
        raise ValueError("Threads 초안은 없거나 정확히 2개여야 합니다.")
    for index, post in enumerate(threads, 1):
        if not isinstance(post, dict):
            raise ValueError(f"Threads {index}번째 초안 구조가 올바르지 않습니다.")
        if not isinstance(post.get("title"), str) or not post["title"].strip():
            raise ValueError(f"Threads {index}번째 초안 제목이 비어 있습니다.")
        if not isinstance(post.get("body"), str) or not post["body"].strip() or len(post["body"]) > 500:
            raise ValueError("Threads 본문은 비어 있지 않고 500자 이하여야 합니다.")
    facebook = package.get("facebook")
    if not isinstance(facebook, dict):
        facebook = {}
    if threads:
        if not isinstance(facebook.get("title"), str) or not facebook["title"].strip():
            facebook["title"] = threads[0]["title"]
        if not isinstance(facebook.get("body"), str) or not facebook["body"].strip():
            facebook["body"] = threads[0]["body"]
    package["threads"] = threads
    package["facebook"] = facebook
    return package


def _safe_http_url(value: object) -> str | None:
    """Return a URL safe for an HTML link, or None for an unsafe/malformed value."""
    candidate = str(value or "").strip()
    has_control = any(ord(char) <= 0x20 or ord(char) == 0x7f for char in candidate)
    if not candidate or "\\" in candidate or has_control:
        return None
    try:
        parsed = urlparse(candidate)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        _ = parsed.port
    except ValueError:
        return None
    return candidate


def _safe_http_urls(values: object) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return [safe for value in values if (safe := _safe_http_url(value)) is not None]


def _evaluate_source_integrity(
    item: dict, trend_report: dict, generated_citations: list | None = None,
) -> dict:
    """Check source URL syntax, duplicates, and whether generated citations are linked.

    This verifies URL structure and list linkage only; it does not fetch pages or
    establish that a source supports a claim or is trustworthy.
    """
    raw_urls = item.get("source_urls") or trend_report.get("citations") or []
    if not isinstance(raw_urls, list):
        raw_urls = []
    generated = generated_citations if isinstance(generated_citations, list) else []
    entries = []
    malformed = []
    duplicates = []
    seen = set()
    for raw in raw_urls:
        value = str(raw or "").strip()
        if not value:
            continue
        if _safe_http_url(value) is None:
            malformed.append(value[:300])
            continue
        parsed = urlparse(value)
        normalized = parsed._replace(
            scheme=parsed.scheme.lower(),
            netloc=parsed.netloc.lower(),
            fragment="",
        ).geturl()
        if normalized in seen:
            duplicates.append(value[:300])
            continue
        seen.add(normalized)
        entries.append(value)
    for raw in generated:
        value = str(raw or "").strip()
        if _safe_http_url(value) is not None:
            parsed = urlparse(value)
            normalized = parsed._replace(scheme=parsed.scheme.lower(), netloc=parsed.netloc.lower(), fragment="").geturl()
            if normalized not in seen:
                seen.add(normalized)
                entries.append(value)
        elif value:
            malformed.append(value[:300])
    base_urls = item.get("source_urls") or trend_report.get("citations") or []
    if not isinstance(base_urls, list):
        base_urls = []
    base_normalized = set()
    for raw in base_urls:
        value = str(raw or "").strip()
        if _safe_http_url(value) is None:
            continue
        parsed = urlparse(value)
        base_normalized.add(parsed._replace(scheme=parsed.scheme.lower(), netloc=parsed.netloc.lower(), fragment="").geturl())
    unlinked = []
    for raw in generated:
        value = str(raw or "").strip()
        try:
            parsed = urlparse(value)
            normalized = parsed._replace(scheme=parsed.scheme.lower(), netloc=parsed.netloc.lower(), fragment="").geturl()
        except ValueError:
            normalized = value
        if value and normalized not in base_normalized:
            unlinked.append(value[:300])
    warnings = []
    if not entries:
        warnings.append("연결된 유효 출처 URL이 없습니다.")
    if malformed:
        warnings.append("HTTP/HTTPS URL 형식이 아닌 출처가 있습니다.")
    if duplicates:
        warnings.append("중복 출처 URL이 있습니다.")
    if unlinked:
        warnings.append("생성 응답의 인용 URL 중 조사 자료 출처 목록에 없는 항목이 있습니다.")
    return {
        "status": "검토 필요" if warnings else "URL 형식·연결 확인",
        "source_count": len(entries),
        "sources": entries,
        "malformed_urls": malformed,
        "duplicate_urls": duplicates,
        "unlinked_citations": unlinked,
        "warnings": warnings,
        "scope_note": "URL 형식과 조사 자료의 출처 목록 연결만 확인했습니다. 원문 접속, 사실 주장과 출처의 관련성, 출처 신뢰도, 최신성은 검증하지 않았습니다.",
    }


def _evaluate_claim_citation_coverage(package: dict, source_urls: list | None = None) -> dict:
    """Flag factual-risk sentences and check for an explicit URL in the same sentence."""
    urls = [str(url).strip() for url in (source_urls or []) if str(url).strip()]
    sections = []
    blog = package.get("blog") or {}
    if isinstance(blog, dict):
        sections.append(("블로그", str(blog.get("body") or "")))
    for index, post in enumerate(package.get("threads") or [], 1):
        if isinstance(post, dict):
            sections.append((f"Threads {index}", str(post.get("body") or "")))
    facebook = package.get("facebook") or {}
    if isinstance(facebook, dict) and facebook.get("body"):
        sections.append(("Facebook", str(facebook.get("body"))))
    pattern = re.compile(
        r"(?:\d|%|퍼센트|원\b|명\b|건\b|년\b|월\b|일\b|분기|통계|조사|발표|집계|기준|정책|법률|시행|증가|감소|최초|최대|최저)"
    )
    candidates = []
    for section, body in sections:
        sentences = re.split(r"(?<=[.!?。])\s+|\n+", body)
        for sentence_index, sentence in enumerate(sentences):
            sentence = sentence.strip()
            if len(sentence) < 18 or not pattern.search(sentence):
                continue
            following = sentences[sentence_index + 1].strip() if sentence_index + 1 < len(sentences) else ""
            attached = [url for url in urls if url in sentence or following.startswith(url)]
            candidates.append({
                "section": section,
                "claim": sentence[:500],
                "citation_attached": bool(attached),
                "attached_sources": attached,
                "status": "문장 내 URL 연결" if attached else "문장별 출처 대조 필요",
            })
    unlinked = [row for row in candidates if not row["citation_attached"]]
    return {
        "status": "문장별 검토 필요" if unlinked else ("후보 문장 없음" if not candidates else "문장 내 URL 연결"),
        "candidate_count": len(candidates),
        "unlinked_count": len(unlinked),
        "claims": candidates[:30],
        "warnings": (["수치·날짜·정책 등 사실 확인이 필요한 문장에 개별 출처 URL이 직접 연결되지 않았습니다."] if unlinked else []),
        "scope_note": "규칙으로 사실 확인 후보 문장을 추출하고 같은 문장 안의 URL만 표시했습니다. URL이 문장에 있어도 출처가 주장을 뒷받침하는지 의미적으로 검증하지 않습니다. 나머지 문장에도 사실 오류가 없다는 뜻은 아닙니다.",
    }


def _evaluate_content_quality(
    package: dict, keyword: str, trend_context: dict | None = None,
) -> dict:
    """Deterministic editorial checklist; this is not factual verification."""
    trend_context = trend_context if isinstance(trend_context, dict) else {}
    blog = package.get("blog") if isinstance(package.get("blog"), dict) else {}
    shorts = package.get("shorts") if isinstance(package.get("shorts"), dict) else {}
    threads = package.get("threads") if isinstance(package.get("threads"), list) else []
    facebook = package.get("facebook") if isinstance(package.get("facebook"), dict) else {}
    body = str(blog.get("body") or "")
    blog_title = str(blog.get("title") or "")
    scenes = shorts.get("scenes") if isinstance(shorts.get("scenes"), list) else []
    headings = sum(1 for line in body.splitlines() if line.strip().startswith("#"))
    thread_bodies = [
        str(row.get("body") or "").strip() for row in threads if isinstance(row, dict)
    ]
    audience_question = str(trend_context.get("audience_question") or "").strip()
    intent_terms = []
    for raw_term in re.findall(r"[가-힣A-Za-z0-9]{2,}", audience_question):
        term = re.sub(
            r"(에서|으로|까지|부터|하나요|인가요|할까요|습니다|합니다|하세요|은|는|이|가|을|를|의|에|로|와|과|도|만)$",
            "", raw_term,
        )
        if len(term) >= 2 and term not in {"어떻게", "무엇을", "무엇이", "어떤", "있나요", "위해서"}:
            intent_terms.append(term)
    intent_hits = sum(
        1 for term in set(intent_terms)
        if term.casefold() in (blog_title + " " + body).casefold()
    )
    intent_is_measurable = len(set(intent_terms)) >= 2
    intent_text = (audience_question + " " + keyword).casefold()
    intent_rules = [
        ("절차형", ("방법", "절차", "준비", "서류", "하는 법", "어떻게", "순서", "단계")),
        ("비교형", ("비교", "차이", "장단점", "추천", "순위", "어느", "vs", "대비")),
        ("거래형", ("구매", "가격", "비용", "신청", "예약", "대출", "가입", "판매", "구입")),
    ]
    intent_type = next((name for name, terms in intent_rules if any(term in intent_text for term in terms)), "정보형")
    intent_answer_terms = {
        "거래형": ("가격", "비용", "신청", "예약", "구매", "조건", "문의", "대상", "자격"),
        "비교형": ("차이", "비교", "장점", "단점", "반면", "기준", "선택"),
        "절차형": ("방법", "절차", "순서", "단계", "준비", "서류", "신청", "먼저", "다음"),
        "정보형": ("이유", "원인", "의미", "개념", "특징", "영향", "배경", "정리"),
    }
    intent_answer_hits = [term for term in intent_answer_terms[intent_type] if term in body.casefold()]
    intent_answer_present = bool(intent_answer_hits)
    hook = str(shorts.get("hook") or "").strip()
    hook_patterns = ("?", "왜", "놓치", "모르", "차이", "실수", "바로", "단 ", "3가지", "5가지", "반전", "하지만", "그런데")
    hook_has_pattern = any(pattern in hook for pattern in hook_patterns)
    checks = [
        ("blog_length", "블로그 본문 1,200자 이상", len(body.strip()) >= 1200, 5),
        ("blog_headings", "블로그 소제목 3개 이상", headings >= 3, 10),
        ("keyword_title", "핵심 키워드가 제목에 포함", bool(keyword and keyword.casefold() in blog_title.casefold()), 5),
        ("keyword_body", "핵심 키워드가 본문에 포함", bool(keyword and keyword.casefold() in body.casefold()), 5),
        ("search_intent", "독자 질문의 핵심어가 제목·본문에 반영", not intent_is_measurable or intent_hits >= min(2, len(set(intent_terms))), 10),
        ("blog_meta", "검색 설명 60~160자", 60 <= len(str(blog.get("meta_description") or "").strip()) <= 160, 5),
        ("shorts_scene_count", "쇼츠 장면 6~8개", 6 <= len(scenes) <= 8, 10),
        ("shorts_hook", "쇼츠 첫 3초 후킹 문장", bool(hook) and len(hook) >= 8, 5),
        ("shorts_hook_pattern", "질문·문제·대비 등 후킹 장치 포함", hook_has_pattern, 5),
        ("shorts_cta", "쇼츠 마무리 행동 유도", bool(str(shorts.get("closing_cta") or "").strip()), 5),
        ("shorts_scene_detail", "각 장면에 화면·자막·내레이션 존재", bool(scenes) and all(isinstance(s, dict) and all(str(s.get(k) or "").strip() for k in ("visual", "caption", "narration")) for s in scenes), 10),
        ("threads_pair", "Threads 독립 초안 2개 및 500자 제한", len(thread_bodies) == 2 and all(0 < len(text) <= 500 for text in thread_bodies), 10),
        ("threads_distinct", "Threads 두 초안의 본문이 서로 다름", len(thread_bodies) == 2 and thread_bodies[0] != thread_bodies[1], 5),
        ("facebook_native", "Facebook 전용 문안이 Threads와 구분됨", bool(str(facebook.get("body") or "").strip()) and str(facebook.get("body") or "").strip() not in thread_bodies, 5),
        ("hashtags", "쇼츠 해시태그 3개 이상", isinstance(shorts.get("hashtags"), list) and len(shorts["hashtags"]) >= 3, 5),
    ]
    if not threads and not facebook:
        checks = [row for row in checks if row[0] not in {"threads_pair", "threads_distinct", "facebook_native"}]
    total_weight = sum(weight for _, _, _, weight in checks)
    score = round(100 * sum(weight for _, _, passed, weight in checks if passed) / total_weight)
    failed = [label for _, label, passed, _ in checks if not passed]
    return {
        "score": score,
        "grade": "양호" if score >= 85 else "보완 권장" if score >= 65 else "수정 필요",
        "checks_passed": sum(1 for _, _, passed, _ in checks if passed),
        "checks_total": len(checks),
        "passed": [label for _, label, passed, _ in checks if passed],
        "warnings": failed,
        "search_intent": {
            "type": intent_type,
            "audience_question": audience_question,
            "keyword_coverage_hits": sorted(set(intent_terms), key=str.casefold),
            "keyword_coverage_count": intent_hits,
            "answer_cues": intent_answer_hits,
            "answer_cue_present": intent_answer_present,
            "status": "답변 단서 발견" if intent_answer_present else "검색 의도 답변 보완 필요",
            "scope_note": "검색 의도 유형과 본문 표현을 규칙으로 추정한 편집 보조 정보입니다. 실제 검색자의 의도나 검색엔진 평가를 측정하지 않습니다.",
        },
        "scope_note": "구조·분량·플랫폼별 편집 체크리스트 점수입니다. 사실 정확성, 출처 신뢰도, 저작권, 실제 성과를 판정하지 않습니다.",
    }


def _build_editorial_recommendations(quality_report: dict, claim_coverage: dict) -> list[dict]:
    """Build non-destructive, actionable revision proposals from review findings."""
    proposals = []
    guidance = {
        "블로그 본문 1,200자 이상": ("블로그 본문", "핵심 설명 뒤에 실제 적용 사례, 예외 조건, 주의사항을 추가하세요."),
        "블로그 소제목 3개 이상": ("블로그 구조", "독자가 궁금해할 질문형 소제목을 3개 이상으로 나누세요."),
        "핵심 키워드가 제목에 포함": ("블로그 제목", "핵심 키워드를 제목 앞부분에 자연스럽게 넣으세요."),
        "핵심 키워드가 본문에 포함": ("블로그 본문", "핵심 키워드와 동의어를 본문 초반에 자연스럽게 반영하세요."),
        "독자 질문의 핵심어가 제목·본문에 반영": ("검색 의도", "독자 질문의 핵심어를 제목과 첫 단락에 반영하고 직접 답변하세요."),
        "검색 설명 60~160자": ("검색 설명", "대상·핵심 효익·본문에서 얻을 정보를 60~160자로 요약하세요."),
        "쇼츠 장면 6~8개": ("쇼츠 구성", "문제 제기부터 해결·행동 유도까지 6~8장면으로 재구성하세요."),
        "쇼츠 첫 3초 후킹 문장": ("쇼츠 후킹", "첫 3초에 독자의 손실·궁금증·문제를 직접 제시하세요."),
        "질문·문제·대비 등 후킹 장치 포함": ("쇼츠 후킹", "일반적인 소개 대신 질문·흔한 실수·예상 밖의 차이를 제시하세요."),
        "쇼츠 마무리 행동 유도": ("쇼츠 CTA", "저장·댓글·공유 중 하나의 행동만 구체적으로 요청하세요."),
        "각 장면에 화면·자막·내레이션 존재": ("쇼츠 장면", "각 장면에 화면 묘사·짧은 자막·말로 읽을 내레이션을 모두 채우세요."),
        "Threads 독립 초안 2개 및 500자 제한": ("Threads", "서로 다른 관점의 독립 게시물 2개를 각각 500자 이내로 작성하세요."),
        "Threads 두 초안의 본문이 서로 다름": ("Threads", "첫 게시물은 문제 제기, 두 번째는 해결·반론 등 역할을 분리하세요."),
        "Facebook 전용 문안이 Threads와 구분됨": ("Facebook", "Facebook용으로 배경 설명과 독자 맥락을 보강한 별도 문안을 작성하세요."),
        "쇼츠 해시태그 3개 이상": ("쇼츠 해시태그", "주제·대상·형식을 대표하는 관련 해시태그를 추가하세요."),
    }
    for warning in quality_report.get("warnings", []):
        area, instruction = guidance.get(warning, ("콘텐츠 편집", "해당 항목을 확인하고 내용을 보완하세요."))
        proposals.append({"area": area, "original": warning, "proposal": instruction, "reason": "편집 품질 점검에서 미통과"})
    intent = quality_report.get("search_intent") or {}
    if not intent.get("answer_cue_present", True):
        proposals.append({
            "area": "검색 의도 답변",
            "original": str(intent.get("audience_question") or "검색 의도에 맞는 직접 답변"),
            "proposal": "질문에 대한 한 문장 답변을 본문 첫 부분에 배치한 뒤, 근거와 세부 내용을 이어서 설명하세요.",
            "reason": "검색 의도 유형에 맞는 답변 단서를 찾지 못함",
        })
    for row in claim_coverage.get("claims", []):
        if not row.get("citation_attached"):
            proposals.append({
                "area": str(row.get("section") or "사실 확인"),
                "original": str(row.get("claim") or ""),
                "proposal": "원문을 열어 수치·날짜·정책 주장을 대조하세요. 근거가 확인되면 해당 문장 바로 뒤에 출처 URL을 붙이고, 확인되지 않으면 삭제하거나 범위를 좁혀 표현하세요.",
                "reason": "문장에 직접 연결된 출처 URL이 없음",
            })
    return proposals[:40]


def _editorial_recommendation_key(recommendation: dict, knowledge_id: str = "") -> str:
    canonical = json.dumps({"knowledge_id": knowledge_id, "recommendation": recommendation}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
def _editorial_target(recommendation: dict) -> tuple[str, str] | None:
    """Map a revision proposal to one editable preview field; never guess a platform."""
    area = str(recommendation.get("area") or "")
    if area in {"블로그", "블로그 본문", "블로그 구조", "검색 의도", "검색 의도 답변"}:
        return "blog.body", "blog"
    if area == "블로그 제목":
        return "blog.title", "blog"
    if area == "검색 설명":
        return "blog.meta_description", "blog"
    if area == "쇼츠 후킹":
        return "shorts.0.hook", "shorts"
    if area == "Threads 1":
        return "threads.0.body", "threads"
    if area == "Threads 2":
        return "threads.1.body", "threads"
    if area == "Facebook":
        return "facebook.body", "facebook"
    return None

def _read_editorial_target(preview: dict, target: str) -> str:
    value = preview
    for part in target.split("."):
        if part.isdigit():
            if not isinstance(value, list) or int(part) >= len(value):
                return ""
            value = value[int(part)]
        else:
            if not isinstance(value, dict):
                return ""
            value = value.get(part)
    return value if isinstance(value, str) else ""

def _write_editorial_target(preview: dict, target: str, value: str) -> None:
    parts = target.split(".")
    current = preview
    for part in parts[:-1]:
        current = current[int(part)] if part.isdigit() else current[part]
    final = parts[-1]
    if final.isdigit():
        current[int(final)] = value
    else:
        current[final] = value

def _parse_editorial_revision(answer: str) -> dict:
    """Parse a constrained revision response without accepting empty or malformed copy."""
    text = answer.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3].strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("수정 응답에서 JSON 객체를 찾지 못했습니다.")
    try:
        payload, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as error:
        raise ValueError("수정 응답의 JSON 형식이 올바르지 않습니다.") from error
    if not isinstance(payload, dict):
        raise ValueError("수정 응답은 JSON 객체여야 합니다.")
    revised = payload.get("revised_text")
    if not isinstance(revised, str) or not revised.strip():
        raise ValueError("수정 문구가 비어 있습니다.")
    if len(revised) > 40000:
        raise ValueError("수정 문구가 너무 깁니다. 40,000자 이내로 다시 생성하세요.")
    changes = payload.get("changes", [])
    unresolved = payload.get("unresolved_claims", [])
    if not isinstance(changes, list) or any(not isinstance(row, str) for row in changes):
        raise ValueError("수정 내역 형식이 올바르지 않습니다.")
    if not isinstance(unresolved, list) or any(not isinstance(row, str) for row in unresolved):
        raise ValueError("미확인 주장 목록 형식이 올바르지 않습니다.")
    return {"revised_text": revised.strip(), "changes": [row.strip()[:500] for row in changes if row.strip()][:12], "unresolved_claims": [row.strip()[:500] for row in unresolved if row.strip()][:20]}

def _build_editorial_revision_prompt(preview: dict, recommendation: dict, target: str, original_text: str) -> str:
    sources = [str(url) for url in (preview.get("source_urls") or []) if isinstance(url, str)][:20]
    return (
        "선택된 콘텐츠 한 부분만 편집하고 JSON 객체만 반환하세요. "
        '형식: {"revised_text":"수정된 전체 텍스트","changes":["수정한 점"],"unresolved_claims":["추가 확인이 필요한 주장"]}. '
        "원문에 없는 통계·날짜·법률·정책·금액·인용을 만들지 마세요. 출처 URL이 있어도 원문 확인 전 사실로 단정하지 마세요. "
        "불확실한 주장은 삭제하거나 조건부 표현으로 낮추고 unresolved_claims에 기록하세요. 핵심 의미와 고유명사는 보존하세요. "
        f"대상 필드: {target}\n편집 영역: {recommendation.get('area', '')}\n"
        f"문제: {recommendation.get('original', '')}\n수정 방향: {recommendation.get('proposal', '')}\n"
        f"기존 원문:\n{original_text}\n참고 출처 URL(근거 확인 보장 아님):\n" + "\n".join(sources)
    )

def _refresh_preview_editorial_checks(preview: dict) -> None:
    """Recompute deterministic checks after an explicit editorial change."""
    if preview.get("content_model") == "perplexity-free-paste":
        preview["claim_coverage"] = _evaluate_claim_citation_coverage(preview, preview.get("source_urls") or [])
        return
    if preview.get("content_model") == "tak-scout-template":
        preview["claim_coverage"] = _evaluate_claim_citation_coverage(preview, preview.get("source_urls") or [])
        return
    shorts = preview.get("shorts") or []
    package = {
        "blog": preview.get("blog") or {},
        "shorts": shorts[0] if shorts and isinstance(shorts[0], dict) else {},
        "threads": preview.get("threads") or [],
        "facebook": preview.get("facebook") or {},
    }
    quality = _evaluate_content_quality(package, str(preview.get("keyword") or ""))
    claims = _evaluate_claim_citation_coverage(package, preview.get("source_urls") or [])
    preview["quality_report"] = quality
    preview["claim_coverage"] = claims
    preview["editorial_recommendations"] = _build_editorial_recommendations(quality, claims)


def _apply_editorial_revision(
    preview: dict, revision_id: str, applied_by: str, *, confirm_unresolved: bool = False,
) -> None:
    revisions = preview.get("editorial_revisions") or []
    revision = next(
        (row for row in revisions if hmac.compare_digest(str(row.get("revision_id", "")), revision_id)),
        None,
    )
    if not revision or revision.get("status") != "pending_review":
        raise ValueError("수정본이 없거나 이미 처리되었습니다.")
    if revision.get("unresolved_claims") and not confirm_unresolved:
        raise ValueError("추가 확인이 필요한 주장이 있습니다. 원문 대조 후 확인란을 선택하세요.")
    target = str(revision.get("target") or "")
    current_text = _read_editorial_target(preview, target)
    if current_text != revision.get("base_text"):
        raise ValueError("원문이 수정본 생성 이후 변경되었습니다. 최신 원문으로 다시 수정 문구를 생성하세요.")
    revised_text = str(revision.get("revised_text") or "").strip()
    if not revised_text:
        raise ValueError("수정 문구가 비어 있어 적용할 수 없습니다.")
    history = preview.setdefault("editorial_history", [])
    history.insert(0, {
        "target": target,
        "before": current_text,
        "after": revised_text,
        "revision_id": revision_id,
        "applied_at": utc_now(),
        "applied_by": applied_by,
    })
    preview["editorial_history"] = history[:20]
    _write_editorial_target(preview, target, revised_text)
    revision["status"] = "applied"
    revision["applied_at"] = utc_now()
    _refresh_preview_editorial_checks(preview)


def _revert_editorial_revision(preview: dict, revision_id: str) -> None:
    history = preview.get("editorial_history") or []
    record = next(
        (row for row in history if hmac.compare_digest(str(row.get("revision_id", "")), revision_id)),
        None,
    )
    if not record or record.get("reverted_at"):
        raise ValueError("되돌릴 수정 이력을 찾을 수 없거나 이미 복구했습니다.")
    target = str(record.get("target") or "")
    current_text = _read_editorial_target(preview, target)
    if current_text != record.get("after"):
        raise ValueError("수정 적용 이후 원문이 다시 변경되었습니다. 최신 내용을 확인하고 수동 복구하세요.")
    _write_editorial_target(preview, target, str(record.get("before") or ""))
    record["reverted_at"] = utc_now()
    for revision in preview.get("editorial_revisions") or []:
        if hmac.compare_digest(str(revision.get("revision_id", "")), revision_id):
            revision["status"] = "reverted"
            revision["reverted_at"] = record["reverted_at"]
            break
    _refresh_preview_editorial_checks(preview)


def _make_scout_preview(item: dict, report: dict, knowledge: KnowledgeRecord) -> dict:
    title = knowledge.title
    summary = item["summary"]
    source = item["source_urls"][0]
    attribution = item["source_name"]
    published = item.get("published_at")
    source_note = f"출처: {attribution}" + (f" · 발행 시각: {published}" if published else "") + f"\n{source}"
    blog = {
        "title": title,
        "body": f"{title}\n\n{attribution}에서 다룬 소식입니다.\n\n수집 요약\n{summary}\n\n{source_note}",
    }
    hook = "오늘 탁스카우트에서 고른 소식입니다."
    short = {
        "title": title, "hook": hook,
        "body": (
            f"[도입] {hook}\n"
            f"[화면 제목] {title}\n"
            f"[출처 소개] {attribution}에서 전한 내용입니다.\n"
            f"[핵심 요약] {summary}\n"
            "[마무리] 자세한 내용은 원문에서 확인해 보세요."
        ),
    }
    short.update(dict.fromkeys(("youtube_description", "instagram_caption", "tiktok_caption"), f"{title}\n\n{source_note}"))
    package = {"blog": blog, "shorts": {"hook": hook}, "threads": []}
    quality = _evaluate_content_quality(package, title, item)
    coverage = _evaluate_claim_citation_coverage(package, [source])
    age_warning = _scout_age_warning(item)
    relay_warning = (
        " 구글 뉴스 중계 링크만 수집했습니다. 실제 언론사 원문 주소와 사실을 확인하세요."
        if urlparse(source).hostname == "news.google.com" else ""
    )
    return {
        "keyword": title, "knowledge_id": knowledge.id, "created_at": utc_now(),
        "status": "preview_only_not_approved", "content_model": "tak-scout-template",
        "warning": "탁스카우트 RSS 제목·요약을 보관하는 짧은 검토 메모입니다. 긴 블로그 원고나 완성된 쇼츠 대본이 아닙니다. 무료 Perplexity 요청문으로 상세 원고를 작성하세요. 수동 게시 전에 원문과 최신성을 확인하고, 외국어 요약은 번역을 검토하세요."
                   + relay_warning + (" " + age_warning if age_warning else ""),
        "blog": blog, "shorts": [short], "source_urls": [source],
        "quality_report": quality, "claim_coverage": coverage,
        "source_integrity": _evaluate_source_integrity(item, report),
        "editorial_recommendations": _build_editorial_recommendations(quality, coverage),
    }


def _make_preview(
    item: dict, trend_report: dict, provider=None,
    strategy_insights: list[dict] | None = None,
) -> dict:
    urls = item.get("source_urls") or trend_report.get("citations") or []
    if not urls:
        raise ValueError("이 트렌드는 연결된 출처 URL이 없어 콘텐츠 초안을 만들 수 없습니다.")
    keyword = str(item.get("keyword") or "").strip()
    if not keyword:
        raise ValueError("키워드가 비어 있습니다.")
    points = [str(value).strip() for value in item.get("key_points", []) if str(value).strip()]
    points.extend([
        str(item.get("why_now") or ""),
        str(item.get("audience_question") or ""),
        str(item.get("content_angle") or ""),
    ])
    points = list(dict.fromkeys(value for value in points if len(value) >= 12))
    if len(points) < 3 and not (item.get("origin") == "tak-scout" and provider is None and points):
        raise ValueError("콘텐츠 생성에 필요한 독립 근거가 3개 미만입니다.")
    facts = "\n".join([
        f"트렌드 키워드: {keyword}",
        f"요약: {item.get('summary', '')}",
        f"지금 주목하는 이유: {item.get('why_now', '')}",
        f"독자 질문: {item.get('audience_question', '')}",
        f"콘텐츠 관점: {item.get('content_angle', '')}",
        *[f"확인할 핵심 사실: {point}" for point in points],
    ])
    # A topic keyword can recur across days with different source articles.
    # Fingerprint the source set as well, so separate news events never share one
    # KNOWLEDGE/performance lineage merely because their keywords match.
    identity_sources = sorted({str(url).strip() for url in urls if str(url).strip()})
    identity_payload = json.dumps(
        {"keyword": keyword, "source_urls": identity_sources},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    preview_identity = hashlib.sha256(identity_payload.encode("utf-8")).hexdigest()[:16]
    knowledge = KnowledgeRecord(
        id="trend-preview-" + preview_identity,
        source_raw_id="trend-preview:" + preview_identity,
        source_url=urls[0],
        title=str(item.get("blog_title") or keyword),
        domain=str(item.get("category") or "기타"),
        knowledge_type="정보",
        lesson=facts,
        evidence=tuple(f"SOURCE: {url}" for url in urls),
        created_at=utc_now(),
        knowledge_review_status="approved",
        summary=str(item.get("summary") or facts)[:500],
        key_points=tuple(points),
        factual_information=facts,
        current_validity="제공 자료 기준. 발행 전 원문과 최신성 재검증 필요.",
        verification_required=True,
    )
    if provider is not None:
        result = provider.search(
            _build_content_prompt(item, trend_report, strategy_insights),
            search_recency_filter="week",
        )
        package = _parse_content_package(result.answer)
        quality_report = _evaluate_content_quality(package, keyword, item)
        source_integrity = _evaluate_source_integrity(item, trend_report, list(result.citations))
        claim_coverage = _evaluate_claim_citation_coverage(package, list(dict.fromkeys(urls + list(result.citations))))
        editorial_recommendations = _build_editorial_recommendations(quality_report, claim_coverage)
        return {
            "keyword": keyword,
            "quality_report": quality_report,
            "source_integrity": source_integrity,
            "claim_coverage": claim_coverage,
            "editorial_recommendations": editorial_recommendations,
            "knowledge_id": knowledge.id,
            "strategy_insights": strategy_insights or [],
            "created_at": utc_now(),
            "status": "preview_only_not_approved",
            "warning": "Perplexity가 작성한 검토용 초안입니다. 원문 사실 확인과 사람의 승인을 거쳐야 게시할 수 있습니다.",
            "blog": package["blog"],
            "shorts": [{
                "title": package["shorts"].get("title", ""),
                "body": "\\n".join(
                    f"{scene.get('time', '')} | 화면: {scene.get('visual', '')} | "
                    f"자막: {scene.get('caption', '')} | 내레이션: {scene.get('narration', '')}"
                    for scene in package["shorts"]["scenes"]
                ) + "\\n마무리 CTA: " + str(package["shorts"].get("closing_cta", "")),
                "duration_seconds": package["shorts"].get("duration_seconds", 60),
                "hook": package["shorts"].get("hook", ""),
                "scenes": package["shorts"]["scenes"],
                "youtube_description": package["shorts"].get("youtube_description", ""),
                "instagram_caption": package["shorts"].get("instagram_caption", ""),
                "tiktok_caption": package["shorts"].get("tiktok_caption", ""),
                "hashtags": package["shorts"].get("hashtags", []),
            }],
            "threads": package["threads"],
            "facebook": package["facebook"],
            "source_urls": list(dict.fromkeys(urls + list(result.citations))),
            "content_model": result.model,
        }

    if item.get("origin") == "tak-scout":
        return _make_scout_preview(item, trend_report, knowledge)

    # Deterministic template generation makes no external API requests.
    bundle = generate_content_bundle(knowledge)
    offline_package = {
        "blog": asdict(bundle.blog) if bundle.blog else {},
        "shorts": ({"scenes": [asdict(row) for row in bundle.shorts], "hook": "", "closing_cta": "", "hashtags": []}),
        "threads": [asdict(row) for row in bundle.threads],
        "facebook": ({"body": bundle.threads[0].body} if bundle.threads else {}),
    }
    claim_coverage = _evaluate_claim_citation_coverage(offline_package, urls)
    quality_report = _evaluate_content_quality(offline_package, keyword, item)
    editorial_recommendations = _build_editorial_recommendations(quality_report, claim_coverage)
    return {
        "keyword": keyword,
        "quality_report": quality_report,
        "source_integrity": _evaluate_source_integrity(item, trend_report),
        "claim_coverage": claim_coverage,
        "editorial_recommendations": editorial_recommendations,
        "knowledge_id": knowledge.id,
        "strategy_insights": strategy_insights or [],
        "created_at": utc_now(),
        "status": "preview_only_not_approved",
        "warning": "검토용 미승인 미리보기입니다. 사실·인용 원문 확인과 사람의 승인을 거쳐야 게시할 수 있습니다.",
        "blog": asdict(bundle.blog) if bundle.blog else None,
        "shorts": [asdict(row) for row in bundle.shorts],
        "threads": [asdict(row) for row in bundle.threads],
        "facebook": ({"title": bundle.threads[0].title, "body": bundle.threads[0].body} if bundle.threads else {}),
        "source_urls": urls,
    }


def _publishing_platform_readiness(oauth_connections: dict, *, media_available: bool, public_media_ready: bool) -> dict[str, bool]:
    """Enable platform choices only when granted publish scopes and media prerequisites exist."""
    def scopes_for(platform: str) -> set[str]:
        raw = str(oauth_connections.get(platform, {}).get("granted_scopes", ""))
        return {scope for scope in re.split(r"[,\s]+", raw) if scope}

    def connected(platform: str) -> bool:
        connection = oauth_connections.get(platform, {})
        return bool(connection.get("account_id") and str(connection.get("access_token_configured", "")).lower() == "true")

    def token_active(platform: str) -> bool:
        raw_expiry = str(oauth_connections.get(platform, {}).get("expires_at", "")).strip()
        if not raw_expiry:
            return True
        try:
            expiry = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            return expiry.astimezone(timezone.utc) > datetime.now(timezone.utc)
        except (TypeError, ValueError):
            return False

    youtube = oauth_connections.get("youtube_shorts", {})
    facebook = oauth_connections.get("facebook", {})
    raw_tasks = facebook.get("tasks", [])
    tasks = ({str(task) for task in raw_tasks} if isinstance(raw_tasks, (list, tuple, set))
             else {task for task in re.split(r"[,\s]+", str(raw_tasks)) if task})
    return {
        "threads": connected("threads") and token_active("threads") and "threads_content_publish" in scopes_for("threads"),
        "facebook": (connected("facebook") and token_active("facebook") and {"pages_show_list", "pages_read_engagement", "pages_manage_posts"}.issubset(scopes_for("facebook")) and bool({"CREATE_CONTENT", "MANAGE"}.intersection(tasks))),
        "youtube_shorts": (connected("youtube_shorts") and "https://www.googleapis.com/auth/youtube.upload" in scopes_for("youtube_shorts") and str(youtube.get("refresh_token_configured", "")).lower() == "true" and media_available),
        "instagram_reels": (connected("instagram_reels") and token_active("instagram_reels") and {"instagram_business_basic", "instagram_business_content_publish"}.issubset(scopes_for("instagram_reels")) and media_available and public_media_ready),
    }

def _queue_payload_for_platform(
    preview: dict, platform: str, media_asset_id: str = "",
) -> list[dict]:
    """Build platform payloads only when the required text or media asset exists."""
    if platform == "threads":
        payloads = preview.get("threads") or []
        if not payloads:
            raise ValueError("이 콘텐츠에는 Threads 초안이 없습니다.")
        return payloads
    if platform == "facebook":
        facebook = preview.get("facebook") or {}
        if not isinstance(facebook, dict) or not facebook.get("body"):
            posts = preview.get("threads") or []
            facebook = posts[0] if posts else {}
        title = str(facebook.get("title") or "").strip()
        body = str(facebook.get("body") or "").strip()
        message = "\n\n".join(part for part in (title, body) if part).strip()
        if not message:
            raise ValueError("이 콘텐츠에는 Facebook 페이지용 텍스트 초안이 없습니다.")
        return [{"title": title, "body": message}]
    if platform in {"youtube_shorts", "instagram_reels"}:
        asset = _media_asset_store().get_asset(media_asset_id)
        shorts = preview.get("shorts") or []
        if not shorts:
            raise ValueError("이 콘텐츠에는 쇼츠 대본이 없습니다.")
        script = shorts[0]
        title = str(script.get("title") or preview.get("keyword") or "").strip()
        hashtags = [
            str(tag).strip().lstrip("#")
            for tag in (script.get("hashtags") or [])
            if str(tag).strip().lstrip("#")
        ]
        if platform == "youtube_shorts":
            return [{
                "title": title,
                "description": str(script.get("youtube_description") or ""),
                "tags": hashtags,
                "video_path": str(asset.path),
                "media_asset_id": asset.asset_id,
            }]
        caption = str(script.get("instagram_caption") or title).strip()
        missing_hashtags = [f"#{tag}" for tag in hashtags if f"#{tag}" not in caption]
        if missing_hashtags:
            caption = caption + "\n\n" + " ".join(missing_hashtags)
        return [{
            "title": title,
            "caption": caption,
            "media_asset_id": asset.asset_id,
            "share_to_feed": True,
        }]
    if platform == "blog":
        raise ValueError("네이버 블로그는 현재 수동 게시 방식입니다. 원고를 복사해 직접 발행하세요.")
    raise ValueError("지원하지 않는 게시 플랫폼입니다.")


class _CSPNonceHTML(str):
    """HTML returned only by the fixed dashboard renderer with its script nonce."""

    def __new__(cls, value: str, nonce: str):
        instance = super().__new__(cls, value)
        instance.nonce = nonce
        return instance


def _youtube_channel_vault() -> YouTubeChannelVault:
    store = YouTubeWorkflowStore(
        os.getenv("TAK_AUTO_DATA_DSN") or os.getenv("TAK_AUTO_QUEUE_DSN", ""),
        ssl_root_cert=os.getenv("TAK_AUTO_DATA_SSL_ROOT_CERT") or os.getenv("TAK_AUTO_QUEUE_SSL_ROOT_CERT") or "system",
    )
    return YouTubeChannelVault(store, os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))


def _youtube_shorts_page() -> _CSPNonceHTML:
    setup = setup_status("youtube_shorts")
    channel = None
    storage_error = ""
    try:
        vault = _youtube_channel_vault()
        channel = verified_upload_channel(vault)
    except (DocumentStoreError, SocialOAuthError) as error:
        storage_error = str(error)
    except ValueError:
        pass
    ready = bool(channel and setup["ready"])
    if channel:
        label = channel.get("account_name") or channel.get("account_id")
        status = f"연결된 채널 · {escape(str(label))}"
    else:
        status = "채널 연결 또는 업로드 권한 확인이 필요합니다."
    connect = ""
    if setup["ready"] and not storage_error:
        connect = '<p><a href="/connections/oauth/youtube_shorts">Google에서 채널 연결하기</a></p>'
    elif setup["missing"]:
        missing = escape(", ".join(str(name) for name in setup["missing"]))
        connect = f"<p>연결에 필요한 설정 <code>{missing}</code></p>"
    redirect = escape(str(setup.get("redirect_uri") or ""))
    redirect_hint = f"<p>Google에 등록할 콜백 주소 <code>{redirect}</code></p>" if redirect else ""
    storage_notice = f'<p role="status">{escape(storage_error)}</p>' if storage_error else ""
    approve_controls = (
        '<label><input type="checkbox" id="shorts-confirm"> 영상과 게시 문구를 확인했습니다.</label>'
        '<button id="shorts-approve" type="button" disabled>승인하고 비공개 업로드</button>'
        if ready else '<p>채널 연결 후 비공개 업로드를 승인할 수 있습니다.</p>'
    )
    nonce = secrets.token_urlsafe(18)
    page = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>탁자동 · 유튜브 쇼츠 준비</title>
<meta name="tak-shorts-csrf" content="{_LOCAL_CSRF_TOKEN}">
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f3f5f9;color:#182235;font:16px/1.6 system-ui,sans-serif}}
main{{max-width:720px;margin:auto;padding:20px 16px 40px}}section{{background:white;border:1px solid #dfe5ee;border-radius:14px;padding:18px;margin:14px 0}}
h1,h2{{margin:0 0 12px}}h1{{font-size:26px}}h2{{font-size:19px}}a{{color:#2852ba}}
label{{display:grid;gap:5px;margin:12px 0}}input,textarea,button{{font:inherit}}input,textarea{{width:100%;padding:8px;border:1px solid #9ba9bd;border-radius:7px}}
button{{background:#3157c8;color:white;border:0;padding:9px 14px;border-radius:7px;cursor:pointer}}
button:disabled{{opacity:.55;cursor:not-allowed}}input[type=checkbox]{{width:auto;justify-self:start}}
video{{display:block;max-width:100%;max-height:60vh;background:#111;margin:12px 0}}pre{{white-space:pre-wrap;font:inherit}}
code,pre{{overflow-wrap:anywhere}}
</style></head><body><main>
<p><a href="/">블로그 원고로 돌아가기</a></p><h1>유튜브 쇼츠 준비</h1><p><a href="/shorts-distribution">한 영상으로 여러 플랫폼 검토</a></p>
<details {"" if ready else "open"}><summary>채널 연결 상태</summary><p>{status}</p>{connect}{redirect_hint}{storage_notice}</details>
<section><h2>게시 전 미리보기</h2>
<details><summary>설명 파일 함께 불러오기</summary><p>이전에 만든 1분뉴스는 같은 이름의 MP4와 TXT를 함께 선택하면 제목과 기사 출처를 불러옵니다.</p></details>
<label>쇼츠 영상 (MP4) <input id="shorts-file" type="file" accept=".mp4,.txt,video/mp4,text/plain" multiple required></label>
<label>유튜브 제목 <input id="shorts-title" maxlength="100" required></label>
<label>설명 <textarea id="shorts-description" maxlength="5000" rows="4"></textarea></label>
<p>설명 끝에 <a href="{SHORTS_BLOG_URL}" target="_blank" rel="noopener noreferrer">탁지점장 네이버 블로그 주소</a>가 자동으로 들어갑니다.</p>
<button id="shorts-review" type="button">미리보기</button>
<p id="shorts-feedback" role="status"></p>
</section>
<section id="shorts-preview" hidden aria-labelledby="shorts-preview-heading">
<h2 id="shorts-preview-heading" tabindex="-1">검토할 쇼츠</h2>
<p>첫 업로드 공개 범위 · 비공개</p>
<video id="shorts-video" controls playsinline preload="metadata"></video>
<p id="shorts-reviewed-file"></p><h3 id="shorts-reviewed-title"></h3>
<pre id="shorts-reviewed-description"></pre>{approve_controls}
<p id="shorts-upload-status" role="status"></p></section>
</main><script nonce="{nonce}">
const fileInput = document.getElementById("shorts-file");
const title = document.getElementById("shorts-title");
const description = document.getElementById("shorts-description");
const blogUrl = {json.dumps(SHORTS_BLOG_URL)};
const blogFooter = {json.dumps(SHORTS_BLOG_FOOTER, ensure_ascii=False)};
const reviewedDescription = document.getElementById("shorts-reviewed-description");
const feedback = document.getElementById("shorts-feedback");
const video = document.getElementById("shorts-video");
const preview = document.getElementById("shorts-preview");
const approve = document.getElementById("shorts-approve");
const confirmReview = document.getElementById("shorts-confirm");
const uploadStatus = document.getElementById("shorts-upload-status");
const csrf = document.querySelector('meta[name="tak-shorts-csrf"]').content;
let objectUrl;
let reviewed;
let ticket;
let uploading = false;
function clearPreview() {{
  reviewed = undefined;
  ticket = undefined;
  if (approve) {{
    approve.disabled = true;
    confirmReview.checked = false;
  }}
  uploadStatus.textContent = "";
  preview.hidden = true;
  video.removeAttribute("src");
  video.load();
  if (objectUrl) URL.revokeObjectURL(objectUrl);
  objectUrl = undefined;
  feedback.textContent = "";
}}
for (const field of [fileInput, title, description]) field.addEventListener("input", clearPreview);
let selectionVersion = 0;
let newsVideo;
let loadingCaption = false;
fileInput.addEventListener("change", async () => {{
  const version = ++selectionVersion;
  clearPreview();
  if (newsVideo) {{ title.value = ""; description.value = ""; }}
  newsVideo = undefined;
  loadingCaption = false;
  const files = Array.from(fileInput.files);
  if (files.length === 1 && files[0].name.toLowerCase().endsWith(".mp4")) return;
  const mp4 = files.find(file => file.name.toLowerCase().endsWith(".mp4"));
  const caption = files.find(file => file.name.toLowerCase().endsWith(".txt"));
  if (files.length !== 2 || !mp4 || !caption || caption.size > 64 * 1024 ||
      !/^daily-news-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}-part-[12]$/i.test(mp4.name.slice(0,-4)) ||
      mp4.name.slice(0,-4) !== caption.name.slice(0,-4)) {{
    feedback.textContent = "같은 편의 뉴스 MP4와 TXT 또는 MP4 한 개를 선택하세요.";
    return;
  }}
  loadingCaption = true;
  try {{
    const lines = (await caption.text()).trim().split(/\\r?\\n/);
    if (version !== selectionVersion) return;
    const headline = lines.shift().trim();
    const body = lines.join("\\n").trim();
    if (!headline || !body) throw new Error();
    title.value = headline;
    description.value = body;
    newsVideo = mp4;
    feedback.textContent = "영상 제목과 설명을 불러왔습니다. 미리보기에서 확인하세요.";
  }} catch {{
    if (version === selectionVersion) feedback.textContent = "뉴스 설명문을 읽지 못했습니다.";
  }} finally {{
    if (version === selectionVersion) loadingCaption = false;
  }}
}});
video.addEventListener("error", () => {{
  reviewed = undefined;
  ticket = undefined;
  if (approve) approve.disabled = true;
  if (objectUrl) feedback.textContent = "이 브라우저에서 영상을 재생하지 못했습니다. MP4 파일을 확인하세요.";
}});
document.getElementById("shorts-review").addEventListener("click", () => {{
  clearPreview();
  const file = newsVideo || (fileInput.files.length === 1 && fileInput.files[0]);
  if (loadingCaption) {{ feedback.textContent = "설명문을 읽고 있습니다."; return; }}
  if (!file || !file.name.toLowerCase().endsWith(".mp4") || !file.size || file.size > {MAX_VIDEO_BYTES}) {{
    feedback.textContent = "100MB 이하의 MP4 파일을 선택하세요.";
    fileInput.focus();
    return;
  }}
  if (!title.value.trim()) {{
    feedback.textContent = "유튜브 제목을 입력하세요.";
    title.focus();
    return;
  }}
  document.getElementById("shorts-reviewed-file").textContent = file.name;
  document.getElementById("shorts-reviewed-title").textContent = title.value.trim();
  const body = description.value.split("\\n")
    .filter(line => line.trim() !== blogFooter && line.trim() !== blogUrl).join("\\n").trim();
  reviewedDescription.textContent = [body, blogFooter].filter(Boolean).join("\\n\\n");
  reviewed = {{ file, title: title.value.trim(), description: description.value }};
  objectUrl = URL.createObjectURL(file);
  video.src = objectUrl;
  preview.hidden = false;
  document.getElementById("shorts-preview-heading").focus();
}});
async function postShorts(path, body, contentType) {{
  const response = await fetch(path, {{
    method: "POST",
    headers: {{ "Content-Type": contentType, "X-TAK-CSRF": csrf }},
    body,
  }});
  if (!(response.headers.get("Content-Type") || "").includes("application/json")) {{
    throw new Error(response.status === 413 ? "업로드 한도를 초과했습니다. 더 작은 MP4로 시도하세요." : "업로드 응답을 읽지 못했습니다. 로그인과 연결 상태를 확인하세요.");
  }}
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}}
if (approve) {{
  video.addEventListener("loadedmetadata", async () => {{
    const selected = reviewed;
    if (!selected) return;
    try {{
      const checksum = await crypto.subtle.digest("SHA-256", await selected.file.arrayBuffer());
      const digest = Array.from(new Uint8Array(checksum), byte => byte.toString(16).padStart(2, "0")).join("");
      const result = await postShorts("/youtube-shorts/review", JSON.stringify({{
        title: selected.title, description: selected.description, digest, size: selected.file.size,
      }}), "application/json");
      if (reviewed !== selected) return;
      ticket = result.ticket;
      reviewedDescription.textContent = result.description;
      approve.disabled = !confirmReview.checked;
    }} catch (error) {{
      if (reviewed === selected) uploadStatus.textContent = error.message;
    }}
  }});
  confirmReview.addEventListener("change", () => {{
    approve.disabled = uploading || !ticket || !confirmReview.checked;
  }});
  approve.addEventListener("click", async () => {{
    if (uploading || !ticket || !confirmReview.checked || !reviewed) return;
    uploading = true;
    approve.disabled = true;
    const controls = [fileInput, title, description, document.getElementById("shorts-review"), confirmReview];
    for (const control of controls) control.disabled = true;
    uploadStatus.textContent = "유튜브에 비공개로 업로드 중입니다.";
    try {{
      const result = await postShorts("/youtube-shorts/approve",
        new Blob([ticket + "\\n", reviewed.file]), "application/octet-stream");
      const link = document.createElement("a");
      link.href = "https://studio.youtube.com/video/" + encodeURIComponent(result.video_id) + "/edit";
      link.textContent = "YouTube Studio에서 확인";
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      uploadStatus.replaceChildren("비공개 업로드 완료 · ", link);
    }} catch (error) {{
      uploadStatus.textContent = error.message || "업로드 결과를 확인할 수 없습니다. YouTube Studio를 확인하세요.";
    }} finally {{
      ticket = undefined;
      uploading = false;
      for (const control of controls) control.disabled = false;
      confirmReview.checked = false;
    }}
  }});
}}
</script></body></html>"""
    return _CSPNonceHTML(page, nonce)


def _page(
    report: dict | None, previews: list[dict], error: str = "",
    queue_snapshot: dict | None = None, connection_checks: dict | None = None,
    import_values: dict | None = None, approval_archive: list[dict] | None = None,
    distribution_configs: dict | None = None,
) -> _CSPNonceHTML:
    script_nonce = secrets.token_urlsafe(18)
    if approval_archive is None and queue_snapshot is not None:
        approval_archive = _read_json(APPROVAL_ARCHIVE_PATH, [])
    import_values = import_values or {}
    free_mode = _free_mode()
    import_candidate_title = escape(str(import_values.get("candidate_title", [""])[0]), quote=True)
    saved_blog_url = _saved_blog_url(previews)
    import_blog_url = escape(str(import_values.get("blog_url", [saved_blog_url])[0]), quote=True)
    blog_url_field = (
        f'<label>내 블로그 주소 <input name="blog_url" type="url" value="{import_blog_url}" '
        'placeholder="https://blog.naver.com/내아이디"></label>'
    )
    import_settings = ''
    if not free_mode:
        title = escape(str(import_values.get("title", [""])[0]), quote=True)
        source = escape(str(import_values.get("source_url", [""])[0]), quote=True)
        open_settings = ' open' if error and import_values else ''
        import_settings = (
            f'<details id="free-import-source"{open_settings}><summary>제목·원문 주소 수정</summary>'
            f'<label>원고 제목 <input name="title" maxlength="200" value="{title}"></label>'
            f'<label>확인한 공식 원문 URL <input name="source_url" type="url" value="{source}"></label>'
            '</details>'
        )
    import_shorts_checked = ' checked' if import_values.get("include_shorts", [""])[0] == "yes" else ''
    import_combined = escape(str(import_values.get("combined_body", [""])[0]))
    import_blog = escape(str(import_values.get("blog_body", [""])[0]))
    import_shorts = escape(str(import_values.get("shorts_body", [""])[0]))
    if connection_checks is None:
        connection_checks = _read_connection_checks()
    data_storage_persistent = bool(_health_payload().get("storage_persistent"))
    oauth_connections, oauth_storage_error = _read_oauth_connections()
    oauth_setup = _oauth_setup_statuses(oauth_storage_error)
    media_assets = _list_media_assets()
    dashboard_panel = dashboard_script = ""
    if distribution_configs is not None:
        from content_engine.shorts_distribution_page import controls_script, selection

        picker = selection(media_assets, distribution_configs, _LOCAL_CSRF_TOKEN, daily_news=_today_news_review())
        dashboard_panel = (
            '<aside class="dashboard-shorts" id="shorts-workspace" aria-labelledby="dashboard-shorts-title">'
            '<h2 id="dashboard-shorts-title">쇼츠 올리기</h2>'
            '<details><summary>채널 연결 및 비공개 업로드</summary><nav class="dashboard-connections" aria-label="쇼츠 계정 연결">'
            '<a href="/youtube-shorts">유튜브 연결·비공개 업로드</a>'
            '<a href="/connections/oauth/threads">Threads</a>'
            '<a href="/connections/oauth/instagram_reels">Instagram</a></nav></details>'
            f'<div data-shorts-workspace>{picker}</div></aside>'
        )
        dashboard_script = controls_script(script_nonce)
    media_key_ready = len(os.getenv("TAK_AUTO_MEDIA_SIGNING_KEY", "").strip()) >= 32
    public_media_ready = is_public_https_origin(os.getenv("TAK_AUTO_PUBLIC_URL", ""))
    asset_options = "".join(
        f'<option value="{escape(asset.asset_id, quote=True)}">{escape(asset.filename)} · {asset.size_bytes // (1024 * 1024)}MB</option>'
        for asset in media_assets
    )
    readiness = _publishing_platform_readiness(oauth_connections, media_available=bool(media_assets), public_media_ready=public_media_ready)
    platform_options = (
        ('<option value="threads">Threads · 게시 권한 확인됨</option>' if readiness["threads"] else '<option value="threads" disabled>Threads · 계정 및 threads_content_publish 권한 연결 필요</option>')
        + ('<option value="facebook">Facebook 페이지 · 게시 권한 확인됨</option>' if readiness["facebook"] else '<option value="facebook" disabled>Facebook 페이지 · 페이지 게시 권한 연결 필요</option>')
        + ('<option value="youtube_shorts">YouTube Shorts · 업로드 권한 및 MP4 준비됨</option>' if readiness["youtube_shorts"] else '<option value="youtube_shorts" disabled>YouTube Shorts · youtube.upload, refresh token 및 MP4 필요</option>')
        + ('<option value="instagram_reels">Instagram Reels · 게시 권한 및 MP4 준비됨</option>' if readiness["instagram_reels"] else '<option value="instagram_reels" disabled>Instagram Reels · 게시 권한, HTTPS 주소 및 MP4 필요</option>')
        + '<option value="blog" disabled>네이버 블로그 · 수동 게시</option>'
    )
    media_upload_html = (
        '<section class="toolbar"><h2>쇼츠 영상 파일 등록</h2>'
        '<p>완성된 MP4를 등록하면 YouTube Shorts와 Instagram Reels 예약에 연결할 수 있습니다. 최대 100MB.</p>'
        '<input id="media-file" type="file" accept="video/mp4">'
        '<button type="button" id="upload-media">MP4 등록</button>'
        '<p id="media-upload-result" class="meta"></p></section>'
        if media_key_ready else
        '<section class="toolbar"><h2>쇼츠 영상 파일 등록</h2><p class="warning">TAK_AUTO_MEDIA_SIGNING_KEY 설정 후 사용할 수 있습니다.</p></section>'
    )
    media_backup_html = (
        '<section class="toolbar"><h2>등록한 MP4 백업</h2><ul>'
        + "".join(
            f'<li><a href="/media/backup/{asset.asset_id}">{escape(asset.filename)} 내려받기</a> · '
            f'<a href="/media/backup/{asset.asset_id}?manifest=1">검증 정보</a></li>'
            for asset in media_assets
        )
        + '</ul></section>'
        if media_assets else ""
    )
    error_html = f'<div class="error" role="alert">{escape(error)}</div>' if error and not import_values else ""
    if not report:
        report = {}
    trends = report.get("trends", [])
    search_trial = report.get("perplexity_material_trial") or {}
    latest_search = report.get("perplexity_material_latest") or {}
    paid_candidates = []
    if free_mode:
        if search_trial.get("rows"):
            search_trial = {**search_trial, "rows": [
                row for row in search_trial["rows"] if is_article_link(row["source_urls"][0])
                and blog_relevance(row["keyword"], row.get("summary") or "")
            ], "baseline": _free_article_baseline(report)}
        paid_candidates = latest_search.get("rows") or search_trial.get("rows", [])
        if latest_search.get("rows"):
            paid_candidates = distinct_articles(
                row for row in paid_candidates if blog_relevance(row["keyword"], row.get("summary") or "")
            )
            if len(paid_candidates) < len(latest_search["rows"]):
                latest_search = {**latest_search, "notice": f"주제와 중복 여부를 확인해 Perplexity 소재 {len(paid_candidates)}개를 표시합니다."}
            search_trial = {"rows": paid_candidates, "baseline": _free_article_baseline(report)}
        trends = [*trends, *paid_candidates]
    daily_rows = _daily_news_summary_rows(report)
    reviewed_entries = _brief_reviewed_entries(report)
    reviewed_by_id = {row.get("candidate_id"): row for row in reviewed_entries if isinstance(row, dict)}
    finalized_brief = (report.get("daily_brief") or {}).get("finalized") or {}
    finalized_today = (isinstance(finalized_brief, dict)
                       and finalized_brief.get("date") == datetime.now(KST).date().isoformat()
                       and bool(finalized_brief.get("entries")))
    brief_heading = (f"오늘의 뉴스 요약 확정 ({len(finalized_brief['entries'])}개)" if finalized_today
                     else f"뉴스 요약 검토 ({len(reviewed_entries)}/5개)")
    daily_copy = "오늘 모은 뉴스 요약 초안 (원문 검증 전)\n\n" + "\n\n".join(
        f"{index}. {row['title']}\n요약: {row['summary']}\n발행일: {row['published']}\n출처: {row['url']}"
        for index, row in enumerate(daily_rows, 1)
    )
    daily_cards = ""
    for row in daily_rows:
        reviewed = reviewed_by_id.get(row["id"]) or {}
        review_title = escape(str(reviewed.get("title") or row["title"]), quote=True)
        review_summary = escape(str(reviewed.get("summary") or ""))
        review_source = escape(str(reviewed.get("source_url") or ""), quote=True)
        date_value = str(reviewed.get("published") or "")
        review_date = escape(date_value if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_value) else "", quote=True)
        daily_cards += (
            f'<li><details><summary>{"확인됨 · " if reviewed else "검토 필요 · "}{escape(row["title"])}</summary>'
            f'<p class="meta">피드 문구: {escape(row["summary"])}</p>'
            f'<p><a href="{escape(row["url"], quote=True)}" target="_blank" rel="noopener">후보 링크 열기</a></p>'
            '<form method="post" action="/news-brief/review">'
            f'<input type="hidden" name="candidate_id" value="{row["id"]}">'
            f'<label>확인한 기사 제목 <input name="title" maxlength="200" required value="{review_title}"></label>'
            f'<label>확인한 요약 <textarea name="summary" minlength="40" maxlength="600" required rows="4" placeholder="원문을 읽고 확인한 사실을 2~3문장으로 직접 요약하세요.">{review_summary}</textarea></label>'
            f'<label>기사 원문 주소 <input type="url" name="source_url" required placeholder="https://..." value="{review_source}"></label>'
            f'<label>원문 발행일 <input type="date" name="published" required value="{review_date}"></label>'
            '<label class="meta"><input type="checkbox" name="source_checked" value="yes" required>기사 원문과 날짜를 직접 확인했습니다.</label>'
            '<button type="submit">검토한 요약 저장</button></form></details></li>'
        )
    reviewed_cards = "".join(
        f'<li><b>{escape(str(row.get("title") or ""))}</b> · {escape(str(row.get("published") or ""))}'
        f'<p>{escape(str(row.get("summary") or ""))}</p>'
        f'<p><a href="{escape(str(row.get("source_url") or ""), quote=True)}" target="_blank" rel="noopener">확인한 원문</a></p>'
        '<form method="post" action="/news-brief/remove">'
        f'<input type="hidden" name="candidate_id" value="{escape(str(row.get("candidate_id") or ""), quote=True)}">'
        '<button type="submit" class="secondary">요약 제외</button></form></li>'
        for row in reviewed_entries if isinstance(row, dict)
    )
    finalized_copy = ""
    finalized_html = ""
    storyboard_html = ""
    if finalized_today:
        finalized_copy = "오늘의 뉴스 요약 확정본 · " + str(finalized_brief.get("date") or "") + "\n\n" + "\n\n".join(
            f"{index}. {row['title']}\n{row['summary']}\n발행일: {row['published']}\n원문: {row['source_url']}"
            for index, row in enumerate(finalized_brief["entries"], 1)
        )
        finalized_html = (
            f'<p><b>{escape(str(finalized_brief.get("date") or ""))} 확정본 · {len(finalized_brief["entries"])}개</b></p>'
            '<button type="button" class="secondary copy" data-copy="finalized-news-copy">확정본 복사</button>'
            '<a href="/news-brief/final.json">확정본 JSON 내려받기</a>'
            '<ol>' + "".join(
                f'<li>{escape(str(row.get("title") or ""))} · {escape(str(row.get("published") or ""))}</li>'
                for row in finalized_brief["entries"] if isinstance(row, dict)
            ) + '</ol>'
            f'<pre id="finalized-news-copy" hidden>{escape(finalized_copy)}</pre>'
        )
        try:
            storyboard = build_news_digest_storyboard(finalized_brief, today=datetime.now(KST).date())
        except NewsDigestPlanError:
            storyboard = None
        if storyboard:
            storyboard_copy = "\n\n".join(
                f"{video['title']}\n첫 장면: {video['opening']}\n\n" + "\n\n".join(
                    f"뉴스 {story['number']}. {story['headline']}\n내레이션 초안: {story['narration_draft']}\n원문: {story['source_url']}"
                    for story in video["stories"]
                ) + f"\n\n마무리: {video['closing']}"
                for video in storyboard["videos"]
            )
            storyboard_html = (
                '<details><summary>쇼츠 구성안 · 검토 필요</summary>'
                f'<p>{storyboard["video_count"]}편으로 나눴습니다. 긴 제목·요약 {storyboard["needs_shortening_count"]}건은 영상 길이에 맞게 줄여야 합니다. '
                '이 구성안은 영상이나 게시물이 아닙니다.</p>'
                '<button type="button" class="secondary copy" data-copy="news-storyboard-copy">쇼츠 구성안 복사</button> '
                '<a href="/news-brief/shorts-plan.json">구성안 JSON 내려받기</a> · '
                '<a href="/youtube-shorts">완성한 뉴스 쇼츠 업로드</a>'
                f'<pre id="news-storyboard-copy">{escape(storyboard_copy)}</pre></details>'
            )
    accepted_insights = [
        row for row in load_insights(INSIGHTS_PATH)
        if row.status == STATUS_ACCEPTED and row.result != "INSUFFICIENT_SAMPLE"
    ]
    accepted_insights = sorted(accepted_insights, key=lambda row: row.created_at, reverse=True)[:20]
    cards = []
    candidate_options = []
    indexed_trends = list(enumerate(trends))
    if free_mode:
        # Keep the stored index for /generate even when the picker order changes.
        indexed_trends = [
            (index, item) for index, item in indexed_trends
            if item.get("origin") in {"tak-scout", "perplexity-search"}
            and blog_relevance(str(item.get("keyword") or ""), str(item.get("summary") or ""))
        ]
        indexed_trends.sort(key=lambda pair: (
            pair[1].get("origin") == "perplexity-search",
            blog_relevance(pair[1]["keyword"], pair[1].get("summary") or ""),
        ), reverse=True)
    for index, item in indexed_trends:
        scout_age_warning = _scout_age_warning(item)
        scout_age_html = (
            f'<p class="warning">{escape(scout_age_warning)}</p>'
            '<label class="meta"><input type="checkbox" name="confirm_source_age" value="yes" required>'
            '원문 날짜를 확인했고 이 후보로 초안을 만들겠습니다.</label>'
        ) if scout_age_warning else ""
        sources = " ".join(
            f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener">출처 {i}</a>'
            for i, url in enumerate(_safe_http_urls(item.get("source_urls", [])), 1)
        )
        is_perplexity = item.get("origin") == "perplexity-search"
        source_metadata = " · ".join(str(item.get(field) or "")[:80] for field in ("source_name", "published_at")).strip(" ·")
        prompt = _free_perplexity_prompt(item, include_shorts=False) if is_perplexity or item.get("origin") == "tak-scout" else ""
        if prompt:
            title = escape(str(item.get("keyword") or "제목 없는 후보"))
            provider_label = ('Perplexity · ' if is_perplexity else '무료 · ') if paid_candidates else ''
            candidate_options.append(f'<option value="{index}" data-search-sample="{str(is_perplexity).lower()}">{provider_label}{title}</option>')
        check_prompt = _candidate_check_prompt(item) if item.get("origin") == "tak-scout" else ""
        check_html = (
            '<details><summary>후보 근거 확인 (선택)</summary>'
            f'<button type="button" class="check-candidate" data-copy="check-prompt-{index}">Perplexity에서 확인</button>'
            f'<pre id="check-prompt-{index}">{escape(check_prompt)}</pre>'
            '<p class="meta">Perplexity 웹사이트에서 원문과 날짜를 확인한 뒤 원고를 만드세요. 이 버튼은 API 충전액을 사용하지 않습니다.</p>'
            '</details>'
        ) if check_prompt else ""
        prompt_html = (
            f'<div class="prompt-actions" data-import-title="{escape(str(item.get("keyword", ""))[:200], quote=True)}">'
            f'<button type="button" class="prepare-import" data-copy="prompt-{index}">요청문만 복사</button>'
            '<button type="button" class="open-perplexity">복사하고 Perplexity 열기</button>'
            '<p class="meta prompt-status" role="status"></p></div>'
            '<details><summary>요청문 보기 · 직접 복사</summary>'
            f'<pre id="prompt-{index}">{escape(prompt)}</pre>'
            '<p class="meta">Perplexity에 요청문을 붙여 넣으세요. 공식 기사 원문과 날짜를 확인한 다음, '
            '이 탭 아래의 원고 칸에 답변 전체를 붙여 넣으면 됩니다.</p>'
            '<a href="https://www.perplexity.ai/" target="_blank" rel="noopener noreferrer">Perplexity 열기</a></details>'
        ) if prompt else ""
        cards.append(f"""
<article class="trend" data-candidate-index="{index}">
  <div class="meta">{escape(str(item.get('category', '기타')))}</div>
  <h3>{escape(str(item.get('keyword', '')))}</h3>
  {f'<p class="meta">{escape(source_metadata)}</p>' if is_perplexity and source_metadata else ''}
  <p>{escape(str(item.get('summary', '')))}</p>
  <div class="stage-two">
    <p><b>왜 지금?</b> {escape(str(item.get('why_now', '')))}</p>
    <p><b>독자 질문</b> {escape(str(item.get('audience_question', '')))}</p>
    <p><b>콘텐츠 관점</b> {escape(str(item.get('content_angle', '')))}</p>
    <p class="hook">쇼츠 후킹: {escape(str(item.get('shorts_hook', '')))}</p>
  </div>
  <p class="meta">{sources}</p>
  {prompt_html}
  {check_html}
  <form method="post" action="/generate" class="stage-two"><input type="hidden" name="index" value="{index}">
    {scout_age_html}
    {''.join(f'<label class="meta"><input type="checkbox" name="insight_id" value="{escape(row.insight_id, quote=True)}"> 성과 참고: {escape(row.platform)} · {escape(row.metric)} · {escape(row.result)} · 표본 {row.sample_size}건</label>' for row in accepted_insights if item.get("origin") != "tak-scout")}
    <p class="meta">사람이 승인한 과거 성과를 선택하면 후킹·구성 참고자료로만 반영합니다. 선택하지 않아도 생성할 수 있습니다. 최대 5개.</p>
    <button type="submit">블로그·쇼츠 초안 생성</button></form>
</article>""")
    preview_cards = []
    draft_options = []
    preview_order = sorted(range(len(previews)), key=lambda index: not _blog_is_finalized(previews[index]))
    for preview_index in preview_order:
        preview = previews[preview_index]
        blog = preview.get("blog") or {}
        blog_title, copy_body = _clean_blog(str(blog.get("body", "")), str(blog.get("title") or ""))
        if preview.get("content_model") == "perplexity-free-paste":
            copy_body = _without_pasted_source(copy_body)
        blog_title = blog_title or str(preview.get("keyword") or "").strip()
        shorts = preview.get("shorts") or []
        threads = preview.get("threads") or []
        facebook_post = preview.get("facebook") or (threads[0] if threads else {})
        facebook_message = "\n\n".join(
            part for part in (
                str(facebook_post.get("title") or "").strip(),
                str(facebook_post.get("body") or "").strip(),
            ) if part
        )
        strategy_insights = preview.get("strategy_insights") or []
        strategy_feedback_html = (
            '<div class="warning"><b>사람이 승인한 성과 참고자료 적용</b><ul>'
            + "".join(
                f'<li>{escape(str(row.get("platform", "")))} · {escape(str(row.get("metric", "")))} · '
                f'{escape(str(row.get("result", "")))} · 표본 {escape(str(row.get("sample_size", 0)))}건 '
                f'({escape(str(row.get("insight_id", "")))})</li>'
                for row in strategy_insights if isinstance(row, dict)
            )
            + '</ul><p class="meta">과거 성과 관찰을 형식 참고로만 사용했습니다. 이번 콘텐츠의 성과를 보장하지 않습니다.</p></div>'
            if strategy_insights else
            '<p class="meta">성과 인사이트를 생성 참고자료로 선택하지 않았습니다.</p>'
        )
        claim_coverage = preview.get("claim_coverage") or {}
        claim_feedback_html = (
            '<div class="toolbar"><b>문장별 사실 확인 후보: '
            + escape(str(claim_coverage.get("status", "미평가"))) + '</b><p class="meta">'
            + str(int(claim_coverage.get("candidate_count", 0))) + '개 후보 · 출처 직접 연결이 필요한 문장 '
            + str(int(claim_coverage.get("unlinked_count", 0))) + '개</p><ul>'
            + "".join('<li><b>' + escape(str(row.get("section", ""))) + ' · ' + escape(str(row.get("status", ""))) + '</b><br>' + escape(str(row.get("claim", ""))) + '</li>' for row in claim_coverage.get("claims", []))
            + "".join('<li>' + escape(str(value)) + '</li>' for value in claim_coverage.get("warnings", []))
            + '</ul><p class="meta">' + escape(str(claim_coverage.get("scope_note", ""))) + '</p></div>'
        )
        source_integrity = preview.get("source_integrity") or {}
        source_feedback_html = (
            '<div class="toolbar"><b>출처 URL 확인: '
            + escape(str(source_integrity.get("status", "미평가"))) + '</b><p class="meta">'
            + escape(str(source_integrity.get("source_count", 0))) + '개 URL 확인</p><ul>'
            + "".join("<li>" + escape(str(value)) + "</li>" for value in source_integrity.get("warnings", []))
            + "".join('<li><a href="' + escape(url, quote=True) + '" target="_blank" rel="noopener">' + escape(url) + '</a></li>' for url in _safe_http_urls(source_integrity.get("sources", [])))
            + '</ul><p class="meta">' + escape(str(source_integrity.get("scope_note", ""))) + '</p></div>'
        )
        editorial_recommendations = preview.get("editorial_recommendations") or []
        recommendation_rows = []
        for recommendation_index, row in enumerate(editorial_recommendations):
            target_info = _editorial_target(row)
            if target_info:
                action = (
                    f'<form method="post" action="/editorial/revise"><input type="hidden" name="preview_index" value="{preview_index}">'
                    f'<input type="hidden" name="recommendation_index" value="{recommendation_index}">'
                    f'<input type="hidden" name="recommendation_key" value="{_editorial_recommendation_key(row, str(preview.get("knowledge_id") or ""))}"><button type="submit" class="secondary">이 항목 수정 문구 만들기</button></form>'
                )
            else:
                action = '<p class="meta">이 항목은 현재 자동 수정 대상이 아닙니다. 안내에 따라 직접 점검하세요.</p>'
            recommendation_rows.append(
                '<li><b>' + escape(str(row.get("area", ""))) + '</b>'
                + '<p class="meta">점검 항목: ' + escape(str(row.get("original", ""))) + '</p>'
                + '<p>' + escape(str(row.get("proposal", ""))) + '</p>'
                + '<p class="meta">제안 이유: ' + escape(str(row.get("reason", ""))) + '</p>' + action + '</li>'
            )
        editorial_recommendations_html = (
            '<div class="toolbar"><b>원문 보존형 수정 제안 · ' + str(len(editorial_recommendations)) + '건</b><ol>'
            + "".join(recommendation_rows)
            + '</ol><p class="meta">수정 문구 생성은 별도 요청이며, 생성 후에도 운영자가 비교·검토하고 직접 적용해야 합니다.</p></div>'
        )
        editorial_revisions = preview.get("editorial_revisions") or []
        revision_cards = []
        for revision in editorial_revisions:
            pending = revision.get("status") == "pending_review"
            citation_text = " · ".join(str(url) for url in revision.get("citations", []))
            if pending:
                acknowledgement = (
                    '<label class="meta"><input type="checkbox" name="confirm_unresolved" value="1" required> 추가 확인이 필요한 주장을 원문과 대조했습니다.</label>'
                    if revision.get("unresolved_claims") else ""
                )
                apply_form = (
                    f'<form method="post" action="/editorial/apply"><input type="hidden" name="preview_index" value="{preview_index}">'
                    f'<input type="hidden" name="revision_id" value="{escape(str(revision.get("revision_id", "")), quote=True)}">'
                    + acknowledgement + '<button type="submit">이 수정본 적용</button></form>'
                )
            elif revision.get("status") == "applied":
                apply_form = '<p class="meta">적용 완료</p>'
            else:
                apply_form = '<p class="meta">처리 완료</p>'
            revision_cards.append(
                '<article class="draft"><b>' + escape(str(revision.get("area", "수정본"))) + ' · ' + escape(str(revision.get("status", ""))) + '</b>'
                + '<p class="meta">원문</p><pre>' + escape(str(revision.get("base_text", ""))) + '</pre>'
                + '<p class="meta">수정 제안</p><pre>' + escape(str(revision.get("revised_text", ""))) + '</pre>'
                + '<p class="meta">수정 내역: ' + escape(" · ".join(revision.get("changes", []))) + '</p>'
                + '<p class="meta">AI 추가 참고 URL(원문 확인 필요): ' + escape(citation_text) + '</p>'
                + ('<p class="warning">추가 확인 필요: ' + escape(" · ".join(revision.get("unresolved_claims", []))) + '</p>' if revision.get("unresolved_claims") else '')
                + apply_form + '</article>'
            )
        editorial_revisions_html = (
            '<div class="toolbar"><b>수정 전후 비교 · ' + str(len(editorial_revisions)) + '건</b>'
            + "".join(revision_cards) + '</div>'
        ) if editorial_revisions else ""
        editorial_history = preview.get("editorial_history") or []
        history_cards = []
        for history in editorial_history:
            if history.get("reverted_at"):
                history_action = '<p class="meta">원문 복구 완료</p>'
            else:
                history_action = (
                    f'<form method="post" action="/editorial/revert"><input type="hidden" name="preview_index" value="{preview_index}">'
                    f'<input type="hidden" name="revision_id" value="{escape(str(history.get("revision_id", "")), quote=True)}">'
                    '<button type="submit" class="secondary">이 수정 적용 되돌리기</button></form>'
                )
            history_cards.append(
                '<article class="draft"><b>' + escape(str(history.get("target", ""))) + '</b>'
                + '<p class="meta">적용 전</p><pre>' + escape(str(history.get("before", ""))) + '</pre>'
                + '<p class="meta">적용 후</p><pre>' + escape(str(history.get("after", ""))) + '</pre>'
                + history_action + '</article>'
            )
        editorial_history_html = (
            '<div class="toolbar"><b>수정 이력 및 복구 · ' + str(len(editorial_history)) + '건</b>'
            + "".join(history_cards) + '</div>'
        ) if editorial_history else ""
        quality_report = preview.get("quality_report") or {}
        search_intent = quality_report.get("search_intent") or {}
        search_intent_html = (
            '<div class="toolbar"><b>검색 의도 점검: '
            + escape(str(search_intent.get("type", "미분류"))) + ' · '
            + escape(str(search_intent.get("status", "미평가"))) + '</b><p class="meta">'
            + '독자 질문 핵심어 ' + escape(str(search_intent.get("keyword_coverage_count", 0)))
            + '개 반영 · 답변 단서: '
            + escape(", ".join(search_intent.get("answer_cues", [])) or "발견되지 않음")
            + '</p><p class="meta">' + escape(str(search_intent.get("scope_note", ""))) + '</p></div>'
        )
        quality_feedback_html = (
            '<div class="toolbar"><b>콘텐츠 구조 품질 체크: '
            + escape(str(quality_report.get("score", 0))) + '/100 · '
            + escape(str(quality_report.get("grade", "미평가"))) + '</b><p class="meta">'
            + escape(str(quality_report.get("checks_passed", 0))) + ' / '
            + escape(str(quality_report.get("checks_total", 0))) + '개 항목 통과</p><ul>'
            + "".join("<li>" + escape(str(value)) + "</li>" for value in quality_report.get("warnings", []))
            + '</ul><p class="meta">' + escape(str(quality_report.get("scope_note", ""))) + '</p></div>'
        )
        scout_edit_html = ""
        if preview.get("content_model") in {"tak-scout-template", "perplexity-free-paste"}:
            edit_forms = []
            targets = [("blog.body", "블로그 원고")]
            if shorts:
                targets.append(("shorts.0.body", "쇼츠 대본"))
            for target, label in targets:
                current = _read_editorial_target(preview, target)
                current_hash = hashlib.sha256(current.encode("utf-8")).hexdigest()
                edit_forms.append(
                    f'<form method="post" action="/scout/edit">'
                    f'<input type="hidden" name="preview_index" value="{preview_index}">'
                    f'<input type="hidden" name="target" value="{target}">'
                    f'<input type="hidden" name="base_hash" value="{current_hash}">'
                    f'<label>{label} 직접 수정<textarea name="body" maxlength="8000" rows="8" required>{escape(current)}</textarea></label>'
                    '<button type="submit">수정한 원고 저장</button></form>'
                )
            scout_edit_html = '<details><summary>원고 직접 수정</summary>' + "".join(edit_forms) + '</details>'
        draft_fingerprint = _draft_fingerprint(preview)
        draft_options.append(f'<option value="draft-{draft_fingerprint}">{escape(blog_title or "제목 없는 원고")}</option>')
        review_details = (
            quality_feedback_html + search_intent_html + editorial_recommendations_html
            + editorial_revisions_html + editorial_history_html + scout_edit_html
            + source_feedback_html + claim_feedback_html + strategy_feedback_html
        )
        if free_mode and review_details.strip():
            review_details = '<details><summary>원문 검토·원고 수정</summary>' + review_details + '</details>'
        copy_id = f"blog-{len(preview_cards)}"
        author_url = _safe_http_url(preview.get("author_blog_url")) or saved_blog_url or SHORTS_BLOG_URL
        body_preview = _blog_copy_preview(copy_body, copy_id, author_url)
        if free_mode:
            body_preview = '<details><summary>본문 미리보기</summary>' + body_preview + '</details>'
        source_links = " ".join(f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener">원문 확인</a>'
                                for url in _safe_http_urls(preview.get("source_urls", [])))
        sources_html = f'<p class="meta">{source_links}</p>' if source_links else ''
        preview_cards.append(f"""
<section class="preview" id="draft-{draft_fingerprint}">
  <h2>{escape(str(preview.get('keyword', '')))} {'확정된 블로그 원고' if _blog_is_finalized(preview) else '콘텐츠 미리보기'}</h2>
  {'<p class="meta">노1에서 확인하고 확정한 원고입니다. 게시 전 원문과 최신 정보를 다시 확인하세요.</p>' if _blog_is_finalized(preview) else ''}
  <p class="meta stage-two">KNOWLEDGE ID: {escape(str(preview.get('knowledge_id') or ''))} · <a href="/performance?knowledge_id={escape(str(preview.get('knowledge_id') or ''), quote=True)}">이 주제의 플랫폼별 성과 보기</a></p>
  <p class="warning">{escape(str(preview.get('warning', '')))}</p>
  {sources_html if free_mode else ''}
  {'' if free_mode else review_details}
  <div class="blog-copy-actions">
    <button type="button" class="secondary copy" data-copy="blog-title-{len(preview_cards)}">제목만 복사</button>
    <button type="button" class="copy blog-body-copy" data-copy="blog-{len(preview_cards)}">본문만 복사(해시태그 포함)</button>
  </div>
  {_blog_copy_choice(copy_id)}
  <p class="blog-title-text"><b>제목</b> <span id="blog-title-{len(preview_cards)}">{escape(blog_title)}</span></p>
  {body_preview}
  {review_details if free_mode else ''}
  {f'<h3>유튜브 쇼츠 · {len(shorts)}편</h3>' if shorts else ''}
  {"".join(f'<div class="draft"><b>{escape(str(row.get("title", "")))}</b><p><b>첫 3초 후킹</b>: {escape(str(row.get("hook", "")))}</p><button type="button" class="secondary copy" data-copy="short-{len(preview_cards)}-{i}">쇼츠 대본 복사</button><pre id="short-{len(preview_cards)}-{i}">{escape(str(row.get("body", "")))}</pre></div>' for i, row in enumerate(shorts))}
  <div class="stage-two">
  {"".join(f'<div class="draft"><b>{label}</b><button type="button" class="secondary copy" data-copy="caption-{len(preview_cards)}-{i}">문안 복사</button><pre id="caption-{len(preview_cards)}-{i}">{escape(str(shorts[i].get(field, "")))}</pre></div>' for i in range(len(shorts)) for label, field in [("YouTube 설명란", "youtube_description"), ("Instagram 릴스 문안", "instagram_caption")])}
  {"".join(f'<p class="meta">해시태그: {escape(" ".join("#" + str(tag).lstrip("#") for tag in shorts[i].get("hashtags", [])))}</p>' for i in range(len(shorts)))}
  <h3>Threads · {len(threads)}편</h3>
  {"".join(f'<div class="draft"><b>{escape(str(row.get("title", "")))}</b><button type="button" class="secondary copy" data-copy="thread-{len(preview_cards)}-{i}">Threads 글 복사</button><pre id="thread-{len(preview_cards)}-{i}">{escape(str(row.get("body", "")))}</pre></div>' for i, row in enumerate(threads))}
  <h3>Facebook 페이지 게시문 · {escape(str(facebook_post.get("title") or ""))}</h3>
  <button type="button" class="secondary copy" data-copy="facebook-{len(preview_cards)}">Facebook 글 복사</button>
  <pre id="facebook-{len(preview_cards)}">{escape(facebook_message)}</pre>
  </div>
  {sources_html if not free_mode else ''}
  <details class="stage-two"><summary>플랫폼 게시 예약 및 승인</summary>
    <p class="warning">승인 후에도 실제 게시 기능은 기본 비활성 상태입니다.</p>
    <form method="post" action="/queue/approve" class="queue-form">
      <input type="hidden" name="preview_index" value="{preview_index}">
      <input type="hidden" name="draft_fingerprint" value="{draft_fingerprint}">
      <label>플랫폼 <select name="platform">{platform_options}</select></label>
      <label>영상 파일 <select name="media_asset_id"><option value="">영상 선택 (영상 플랫폼만)</option>{asset_options}</select></label>
      <p class="meta">영상 플랫폼은 등록한 MP4를 사용합니다. Instagram은 등록한 MP4를, Facebook은 선택한 페이지용 문구를 사용합니다.</p>
      <label>예약 시각 (한국시간) <input type="datetime-local" name="scheduled_at" required></label>
      <button type="submit">승인하고 예약</button>
    </form>
  </details>
</section>""")
    legacy_approval_cards = []
    seen_approvals = set()
    for row in [*(approval_archive or []), *((queue_snapshot or {}).get("items", []))]:
        if not isinstance(row, dict) or row.get("status") != "approved_only":
            continue
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        title = str(payload.get("title") or "확정 원고")
        body = str(payload.get("body") or "")
        if not body or (title, body) in seen_approvals:
            continue
        seen_approvals.add((title, body))
        index = len(legacy_approval_cards)
        legacy_approval_cards.append(
            f'<article class="draft"><h3>{escape(title)}</h3>'
            '<p class="meta">노1에서 승인 기록만 남긴 원고입니다. 이 기록은 외부에 게시하지 않습니다.</p>'
            f'<button type="button" class="secondary copy" data-copy="legacy-approval-{index}">승인 당시 원고 복사</button>'
            + _blog_copy_choice(f"legacy-approval-{index}")
            + _blog_copy_preview(body, f"legacy-approval-{index}", saved_blog_url or SHORTS_BLOG_URL)
            + '</article>'
        )
    legacy_approval_html = (
        '<section class="toolbar free-only"><h2>노1 승인 기록 ' + str(len(legacy_approval_cards))
        + '건</h2>' + ''.join(legacy_approval_cards) + '</section>'
    ) if legacy_approval_cards else ''
    generated = _scout_update_label(report.get("researched_at"))
    free_count = sum(item.get("origin") == "tak-scout" for _, item in indexed_trends)
    candidate_picker = (
        '<label class="step-picker" hidden>블로그 소재 선택<select id="candidate-picker">'
        + ''.join(candidate_options) + '</select></label>'
    ) if free_mode and candidate_options else ''
    draft_picker = (
        '<label class="step-picker" hidden>다른 원고 보기<select id="draft-picker">'
        + ''.join(draft_options) + '</select></label>'
    ) if free_mode and len(draft_options) > 1 else ''
    saved_drafts_html = (
        '<section class="toolbar" data-blog-step="copy" aria-labelledby="saved-drafts">'
        '<h2 id="saved-drafts">블로그에 복사하기</h2>'
        + ('<p class="meta">네이버 블로그의 제목 칸과 본문 칸에 각각 붙여넣으세요.</p>' if previews else '')
        + draft_picker
        + (''.join(preview_cards) or '<p>저장한 원고가 없습니다. <a href="#free-import">답변을 붙여넣어 원고를 저장하세요.</a></p>')
        + '</section>'
    )
    advanced_tools_html = f"""<details class="toolbar blog-tools" open><summary>뉴스 요약·쇼츠·백업</summary>
<details class="toolbar" id="daily-news"><summary>{brief_heading}</summary>
<p class="meta">최근 7일 공개 피드의 후보입니다. 원문과 날짜를 직접 확인하고 요약을 고친 뒤 저장하세요. 확인 전 문구는 게시·쇼츠 제작에 쓰지 마세요.</p>
{finalized_html}
{storyboard_html}
<p>검토한 요약: {len(reviewed_entries)}개 / 확정 가능: 5~10개</p>
{f'<details><summary>저장한 검토 요약 ({len(reviewed_entries)}개)</summary><ol>{reviewed_cards}</ol></details>' if reviewed_entries else ''}
{f'<form method="post" action="/news-brief/finalize"><button type="submit">검토한 뉴스 요약 확정</button></form>' if 5 <= len(reviewed_entries) <= 10 else ''}
{f'<button type="button" class="secondary copy" data-copy="daily-news-copy">미검증 후보 복사</button><ol>{daily_cards}</ol><pre id="daily-news-copy" hidden>{escape(daily_copy)}</pre>' if daily_rows else '<p>무료 후보를 가져오면 최대 10개를 여기에서 볼 수 있습니다.</p>'}
</details>
<section class="toolbar manual-entry"><h2>자료 직접 입력 · 무료</h2>
<p>{"무료 모드: 외부 AI 요청 없이 템플릿 초안을 만듭니다." if _free_mode() else "현재 AI 모드: 조사·생성·자동 수정은 API 이용료가 발생할 수 있습니다."}</p>
<form method="post" action="/manual">
<label>주제 <input name="keyword" maxlength="200" required></label>
<label>출처 URL <input name="source_url" type="url" required></label>
<label>확인한 근거 (각 12자 이상, 3줄 이상)<textarea name="facts" maxlength="12000" rows="5" required></textarea></label>
<button type="submit">자료 저장</button></form></section>
<section class="toolbar stage-two"><h2>최신 트렌드 조사</h2>
<p>Perplexity가 최근 7일 공개 웹 자료를 바탕으로 여러 분야의 키워드 최대 20개를 발굴합니다. 선택 키워드 콘텐츠 생성에도 Perplexity API를 한 번 더 사용합니다.</p>
<form method="post" action="/discover"><button type="submit">Perplexity 최신 트렌드 TOP 20 조사</button></form>
<p class="meta">검색량 순위가 아니라 최신 근거·한국 독자 관련성·콘텐츠 설명 가치에 따른 편집 후보입니다.</p></section>
<div class="stage-two">{connection_dashboard(verification_cache=connection_checks, oauth_connections=oauth_connections, oauth_setup=oauth_setup, oauth_storage_error=oauth_storage_error, excluded_platforms={"tiktok"})}</div>
<div class="stage-two">{media_upload_html}</div>
{media_backup_html}
{saved_drafts_html}
{'<p><a href="/previews/backup">초안 JSON 백업 내려받기</a></p>' if previews else ''}
<details><summary>다른 기기의 원고 백업 가져오기</summary>
<p class="meta">현재 원고는 유지합니다. 완전히 같은 원고만 건너뛰고, 내용이 다른 원고는 같은 주제라도 둘 다 보관합니다. 가져오기 전에 현재 초안을 백업해 두세요.</p>
<p><label>초안 백업 JSON <input type="file" id="preview-backup-file" accept=".json,application/json"></label>
<button type="button" id="restore-preview-backup" data-merge="{'yes' if previews else 'no'}">{'기존 원고와 합치기' if previews else '초안 복구'}</button></p>
<p id="preview-restore-result" class="meta" role="status"></p></details>
</details>
""" if not free_mode else ""
    rendered_page = f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="tak-local-csrf-token" content="{_LOCAL_CSRF_TOKEN}">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>TAK AUTO Trend Factory</title>
<style>
:root{{--bg:#f3f5f9;--ink:#182235;--muted:#65728a;--line:#dfe5ee;--accent:#3157c8}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 system-ui,"Malgun Gothic",sans-serif}}
main{{max-width:1100px;margin:auto;padding:24px 16px 60px}}header{{background:#182744;color:white;border-radius:18px;padding:26px}}
h1{{margin:0;font-size:28px}}header p{{color:#d4def0}}h2{{margin-top:30px}}
.toolbar,.trend,.preview{{background:white;border:1px solid var(--line);border-radius:14px;padding:18px;margin:14px 0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px}}
.trend h3{{font-size:20px;margin:6px 0}}.meta{{color:var(--muted);font-size:13px}}.hook{{font-weight:700;color:#9a4b13}}
button{{border:0;border-radius:9px;padding:11px 15px;background:var(--accent);color:white;font-weight:700;cursor:pointer}}button:disabled{{opacity:.55;cursor:not-allowed}}
button.secondary{{background:#475569}}.error{{background:#fee;border:1px solid #d88;padding:12px;border-radius:10px}}
.warning{{background:#fff4d9;padding:12px;border-radius:9px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:14px/1.7 inherit;background:#f7f8fb;padding:14px;border-radius:9px}}
a{{color:#3157c8}}.draft{{border-top:1px solid var(--line);padding:10px 0}}
.copy{{margin:6px 0}}.copy.done{{background:#16794b}}.blog-copy-actions{{display:flex;gap:8px;flex-wrap:wrap}}
.blog-link-choice{{display:flex;align-items:center;gap:7px;margin:8px 0;cursor:pointer}}.blog-link-choice input{{width:18px;height:18px;margin:0}}
.blog-copy-actions button{{flex:1;min-width:130px}}.preview button.blog-body-copy{{background:#16794b}}
.blog-title-text{{margin:4px 0 8px;overflow-wrap:anywhere}}
.free-mode .stage-two{{display:none}}
.free-mode .manual-entry{{display:none}}
.free-only{{display:none}}.free-mode .free-only{{display:block}}
.free-mode main{{max-width:700px;padding:20px 12px 36px}}
body.has-dashboard main{{max-width:1240px}}
.dashboard-columns{{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(0,1fr);gap:18px;align-items:start}}
.dashboard-blog,.dashboard-shorts{{min-width:0}}
.dashboard-blog>h2,.dashboard-shorts>h2{{margin:0 0 8px;font-size:21px}}
.dashboard-shorts{{margin:14px 0;padding:16px;background:white;border:1px solid var(--line);border-radius:14px}}
.dashboard-shorts section,.dashboard-shorts fieldset{{border:1px solid var(--line);border-radius:10px;padding:12px;margin:10px 0}}
.dashboard-shorts h2{{margin-top:4px}}
.dashboard-shorts small{{display:block;color:var(--muted)}}
.dashboard-shorts video{{max-width:100%;max-height:45vh;background:#111}}
.dashboard-connections,.dashboard-nav{{display:flex;flex-wrap:wrap;gap:10px}}
.dashboard-nav{{margin:12px 0}}.dashboard-nav a{{padding:6px 12px;border:1px solid var(--line);border-radius:9px;background:white;color:#24468f;font-weight:700;text-decoration:none}}
@media(max-width:850px){{.dashboard-columns{{display:block}}.dashboard-shorts{{scroll-margin-top:12px}}}}
.free-mode header{{padding:14px 16px}}
.free-mode .free-only.draft-nav{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:5px}}
.free-mode nav.draft-nav{{padding:0;background:none;border:0;margin:12px 0}}
.draft-nav a{{display:grid;place-items:center;min-height:44px;padding:6px;text-align:center;text-decoration:none;border:1px solid var(--line);border-radius:9px;background:white;font-weight:700;font-size:14px}}
.draft-nav a[aria-current="step"]{{background:var(--accent);border-color:var(--accent);color:white}}
.free-mode [hidden]{{display:none!important}}
.free-mode [data-blog-step] h2{{margin:0 0 8px;font-size:20px}}
.free-mode [data-blog-step] .preview,.free-mode [data-blog-step] .trend{{padding:12px;margin:10px 0 0}}
.free-mode #scout-trends .grid{{display:block}}
.step-picker select{{width:100%;min-height:44px;padding:6px;font-size:16px}}
.step-actions{{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:10px 0}}
.prompt-actions{{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}}
.prompt-actions button{{flex:1 1 200px;min-height:44px}}
.prompt-actions .open-perplexity{{background:white;color:#12613e;border:1px solid #16794b}}
.prompt-status{{flex-basis:100%;margin:0;color:#12613e}}
.prompt-status:empty{{display:none}}
.paste-label{{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}}
#paste-answer{{background:white;color:var(--accent);border:1px solid var(--line);min-height:44px}}
#perplexity-draft-form textarea{{box-sizing:border-box;border:1px solid #9caac0;border-radius:10px;padding:12px;resize:vertical}}
.draft-help,.blog-tools{{margin-top:18px}}
.draft-help ol{{margin:8px 0;padding-inline-start:22px}}
.draft-help li + li{{margin-top:4px}}
summary{{cursor:pointer}}
.prepare-import{{background:#16794b}}
#free-import h2,.preview h2{{margin-top:0}}
#perplexity-draft-form{{display:grid;gap:12px}}
#perplexity-draft-form p{{margin:0}}
#free-import-status:empty{{display:none}}
#perplexity-draft-form textarea,#perplexity-draft-form input[type="text"],#perplexity-draft-form input[type="url"],#perplexity-draft-form input[name="title"]{{width:100%;font-size:16px}}
#perplexity-draft-form button[type="submit"]{{width:100%;font-size:17px}}
table{{width:100%;border-collapse:collapse;background:white}}th,td{{padding:8px;border-bottom:1px solid var(--line);text-align:left;overflow-wrap:anywhere}}.queue-form{{display:flex;flex-wrap:wrap;gap:12px;align-items:end}}label{{display:grid;gap:4px}}
.connection-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:12px;margin-top:16px}}.connection-card{{border:1px solid var(--line);border-radius:12px;padding:14px;background:#fbfcfe}}.connection-heading{{display:flex;align-items:center;gap:9px;flex-wrap:wrap}}.connection-icon{{display:inline-grid;place-items:center;width:30px;height:30px;border-radius:8px;background:#e7edf8;color:#3157c8;font-weight:800}}.connection-login-icon{{position:relative;text-decoration:none;transition:transform .15s,box-shadow .15s}}.connection-login-icon:hover,.connection-login-icon:focus-visible{{transform:translateY(-1px);box-shadow:0 0 0 3px #dbe7ff;outline:none}}.connection-external-mark{{position:absolute;right:-4px;bottom:-4px;display:grid;place-items:center;width:13px;height:13px;border:1px solid white;border-radius:50%;background:#3157c8;color:white;font:10px/1 system-ui}}.connection-login-note{{font-size:13px;color:var(--muted);margin:8px 0 0}}.connection-state{{margin-left:auto;font-size:12px;font-weight:700}}.connection-account{{font-size:18px;font-weight:700;margin:10px 0 2px}}.connection-expiry{{font-size:13px;font-weight:700;color:#956500;margin:2px 0}}.connection-note{{font-size:13px;margin:8px 0 0}}.connection-missing{{font-size:12px;color:#9c3d39;overflow-wrap:anywhere}}.connection-verification-error{{font-size:12px;color:#b42318}}.connection-card form{{margin:8px 0}}.connection-button{{display:inline-block;padding:9px 13px;background:#3157c8;color:white;text-decoration:none;border-radius:9px;font-weight:700}}.connection-card details{{font-size:12px;overflow-wrap:anywhere}}.connection-card code{{overflow-wrap:anywhere}}.state-configured .connection-state,.state-verified .connection-state{{color:#16794b}}.state-expired .connection-state,.state-missing .connection-state,.state-verification_failed .connection-state{{color:#b42318}}.state-manual .connection-state,.state-attention .connection-state{{color:#956500}}
@media(max-width:560px){{h1{{font-size:22px}}.grid{{display:block}}}}
</style></head><body class="{'free-mode' if free_mode else ''} {'has-dashboard' if dashboard_panel else ''}"><main>
<header><h1>{'탁자동 대시보드' if dashboard_panel else ('탁자동 · 블로그 원고' if free_mode else 'TAK AUTO · TREND CONTENT FACTORY')}</h1>
{('<form method="post" action="/logout"><button type="submit">로그아웃</button></form>') if os.getenv("TAK_WEB_USERNAME") else ""}
<p class="stage-two"><a href="/performance" style="color:#d4def0">📈 전체 콘텐츠 성과 대시보드</a> · <a href="/performance/insights" style="color:#d4def0">성과 인사이트</a></p>
{"<p>임시 저장소 사용 중: 영속 저장 경로를 사용할 수 없어 임시 저장소를 사용 중입니다. 재시작·재배포 시 데이터가 사라질 수 있습니다.</p>" if USING_EPHEMERAL_STORAGE and not data_storage_persistent else ""}</header>
{error_html}
{('<nav class="dashboard-nav" aria-label="작업 바로가기"><a href="#blog-workspace">블로그 원고</a><a href="#shorts-workspace">쇼츠 올리기</a><a href="/longform-review">롱폼 검수</a><a href="/longform-review/international">12개 채널 운영</a></nav><div class="dashboard-columns"><section class="dashboard-blog" id="blog-workspace" aria-label="블로그 원고"><h2>블로그 원고</h2>') if dashboard_panel else '<nav><a href="/longform-review">롱폼 검수</a><a href="/longform-review/international">12개 채널 운영</a></nav>'}
<nav class="toolbar draft-nav free-only" aria-label="원고 작업">
<a href="#scout-trends" data-step-link="source">1. 소재 찾기</a>
<a href="#free-import" data-step-link="paste">2. 답변 붙여넣기</a>
<a href="#saved-drafts" data-step-link="copy">3. 원고 복사</a>
</nav>
<section class="toolbar" id="free-import" data-blog-step="paste"><h2>Perplexity 답변 붙여넣기</h2>
<p class="meta">Perplexity에 요청문을 붙여넣고, 완성된 답변 전체를 복사해 아래에 넣으세요.</p>
<form method="post" action="/perplexity/import" id="perplexity-draft-form">
<input type="hidden" name="candidate_title" value="{import_candidate_title}">
<p id="free-import-status" class="meta" role="status"></p>
{f'<p id="free-import-error" class="error" role="alert" tabindex="-1">{escape(error)}</p>' if error and import_values else ''}
<div class="paste-label"><label for="blog-paste">Perplexity 답변 전체</label><button type="button" id="paste-answer" hidden>붙여넣기</button></div>
<textarea id="blog-paste" name="combined_body" maxlength="16000" rows="6" placeholder="복사한 답변을 여기에 붙여넣으세요.">{import_combined}</textarea>
<div id="paste-copy" hidden>
<div class="blog-copy-actions">
<button type="button" class="secondary copy" data-copy="paste-title">제목만 복사</button>
<button type="button" class="copy blog-body-copy" data-copy="paste-body">본문만 복사(해시태그 포함)</button>
</div>
<p class="blog-title-text" id="paste-title"></p>
<details><summary>정리된 본문 확인</summary><pre id="paste-body"></pre></details>
</div>
<button type="submit">원고 저장</button>
{import_settings}
<details><summary>내 블로그 주소 설정 (선택)</summary>{blog_url_field}</details>
<details{" open" if import_blog or import_shorts else ""}><summary>원고를 따로 붙여넣기 (선택)</summary>
<label>블로그 원고 <textarea name="blog_body" maxlength="8000" rows="8">{import_blog}</textarea></label>
<label>쇼츠 대본 <textarea name="shorts_body" maxlength="8000" rows="8">{import_shorts}</textarea></label></details>
</form></section>
{saved_drafts_html if free_mode else ''}
<section class="toolbar" id="scout-trends" data-blog-step="source"><h2>블로그 소재 고르기</h2>
<div class="step-actions"><form method="post" action="/scout/refresh"><button type="submit">{ '무료 소재 다시 찾기' if candidate_options else '무료 소재 찾기' }</button></form><span class="meta">{generated}</span></div>
{'''<div class="step-actions"><form method="post" action="/scout/perplexity"><button type="submit" class="secondary">Perplexity로 소재 더 찾기</button></form><span class="meta">누를 때만 유료 검색 1회 · 약 $0.005</span></div>''' if free_mode else ''}
{f'<p class="meta">{escape(latest_search["notice"])}</p>' if free_mode and latest_search.get("notice") else ''}
{_scout_comparison(search_trial) if free_mode and search_trial else ''}
{candidate_picker}
{f'<p class="meta">{_FEW_BLOG_MATERIALS}</p>' if free_mode and free_count < 3 else ''}
<div class="grid">{''.join(cards) if not free_mode or candidate_options else ''}</div>
<details><summary>소재 가져오기·쇼츠 옵션</summary>
<form method="post" action="/scout/import"><button type="submit">저장된 후보 불러오기</button></form>
<label>다른 곳에서 받은 탁스카우트 JSON <input id="scout-pack" type="file" accept=".json,application/json"></label>
<button type="button" id="scout-import">파일 불러오기</button><p id="scout-import-status" role="status"></p>
<label style="display:flex;align-items:center;gap:8px"><input type="checkbox" form="perplexity-draft-form" name="include_shorts" value="yes"{import_shorts_checked}>쇼츠 대본도 함께 만들기</label>
</details></section>
<details class="toolbar draft-help free-only" id="draft-help"><summary>블로그 원고 사용법</summary>
<ol><li><b>소재 찾기</b>에서 주제를 고르고 <b>요청문만 복사</b>를 누릅니다. 새 탭도 열려면 <b>복사하고 Perplexity 열기</b>를 선택하세요.</li>
<li>Perplexity에 요청문을 붙여넣고 답변 전체를 복사합니다.</li>
<li><a href="#free-import">탁자동에 답변을 붙여넣고</a> <b>원고 저장</b>을 누릅니다. 게시 전 원문을 확인하고 제목과 본문을 각각 복사하세요.</li></ol>
</details>
{advanced_tools_html}
{f'<details class="toolbar"><summary>승인 기록</summary>{legacy_approval_html}</details>' if legacy_approval_html else ''}
<div class="stage-two"><p><a href="/queue/diagnostics">게시 대기열 상태 진단</a> · 저장된 승인 정보와 게시 이력을 읽기 전용으로 확인합니다.</p>\n{queue_dashboard(queue_snapshot or {"items": [], "history": []}, publishing_enabled=os.getenv("TAK_AUTO_PUBLISHING_ENABLED", "").strip().lower() == "true", pending_approvals=len(previews))}</div>
{("</section>" + dashboard_panel + "</div>") if dashboard_panel else ""}<footer><p class="meta">권장 운영: 하루 1~2편 고품질 발행 + 대표 썸네일 1장 첨부 (대량 발행·무관 주제 지양)</p>{POLICY_LINKS}</footer></main>{dashboard_script}<script nonce="{script_nonce}">
const blogSteps = document.body.classList.contains("free-mode") ? [...document.querySelectorAll("[data-blog-step]")] : [];
const stepLinks = document.querySelectorAll("[data-step-link]");
const draftPicker = document.getElementById("draft-picker");
const candidatePicker = document.getElementById("candidate-picker");

function showPickedItem(picker, items, valueOf) {{
  for (const item of items) item.hidden = valueOf(item) !== picker.value;
}}
if (candidatePicker) {{
  const candidates = document.querySelectorAll("[data-candidate-index]");
  const showCandidate = () => showPickedItem(candidatePicker, candidates, (item) => item.dataset.candidateIndex);
  candidatePicker.closest("label").hidden = false;
  if (new URLSearchParams(location.search).get("scout") === "perplexity") {{
    const paid = candidatePicker.querySelector('option[data-search-sample="true"]');
    if (paid) candidatePicker.value = paid.value;
  }}
  candidatePicker.addEventListener("change", showCandidate);
  showCandidate();
}}
if (draftPicker) {{
  draftPicker.closest("label").hidden = false;
  draftPicker.addEventListener("change", () => {{ window.location.hash = draftPicker.value; }});
}}

function revealLinkedSection() {{
  const target = document.getElementById(window.location.hash.slice(1));
  if (blogSteps.length) {{
    const step = target?.closest("[data-blog-step]")?.dataset.blogStep
      || (document.getElementById("free-import-error") ? "paste" : "source");
    for (const panel of blogSteps) panel.hidden = panel.dataset.blogStep !== step;
    for (const link of stepLinks) {{
      if (link.dataset.stepLink === step) link.setAttribute("aria-current", "step");
      else link.removeAttribute("aria-current");
    }}
    if (step === "copy" && draftPicker) {{
      const activeDraft = target?.closest(".preview");
      if (activeDraft) draftPicker.value = activeDraft.id;
      showPickedItem(draftPicker, document.querySelectorAll('[data-blog-step="copy"] .preview'), (item) => item.id);
    }}
    if (target?.closest("[data-blog-step]")) {{ window.scrollTo(0, 0); return; }}
  }}
  let opened = false;
  for (let node = target; node; node = node.parentElement) {{
    if (node.tagName === "DETAILS" && !node.open) {{ node.open = true; opened = true; }}
  }}
  if (opened) target.scrollIntoView();
}}
window.addEventListener("hashchange", revealLinkedSection);
revealLinkedSection();
stepLinks.forEach((link) => {{
  link.addEventListener("click", (event) => {{
    if (window.location.hash === link.hash) {{ event.preventDefault(); revealLinkedSection(); }}
  }});
}});
document.getElementById("scout-import").addEventListener("click", async () => {{
  const button = document.getElementById("scout-import");
  const status = document.getElementById("scout-import-status");
  const file = document.getElementById("scout-pack").files[0];
  if (!file || file.size > {_MAX_SCOUT_PACK_BYTES}) {{
    status.textContent = "2MiB 이하의 탁스카우트 JSON 파일을 선택하세요.";
    return;
  }}
  button.disabled = true;
  try {{
    const response = await fetch("/scout/import", {{
      method: "POST", headers: {{"Content-Type": "application/json", "X-TAK-CSRF": document.querySelector('meta[name="tak-local-csrf-token"]').content}}, body: file
    }});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "탁스카우트 파일을 불러오지 못했습니다.");
    window.location.hash = "scout-trends";
    window.location.reload();
  }} catch (error) {{
    status.textContent = error.message;
    button.disabled = false;
  }}
}});
document.querySelectorAll('form[action="/discover"], form[action="/generate"], form[action="/editorial/revise"], form[action="/scout/perplexity"]').forEach((form) => {{
  form.addEventListener("submit", (event) => {{
    if (form.dataset.submitting === "true") {{ event.preventDefault(); return; }}
    form.dataset.submitting = "true";
    const submitButton = form.querySelector('button[type="submit"]');
    if (submitButton) {{ submitButton.disabled = true; submitButton.textContent = "요청 중..."; }}
  }});
}});
const importForm = document.getElementById("perplexity-draft-form");
const answer = document.getElementById("blog-paste");
const pasteButton = document.getElementById("paste-answer");
const importStatus = document.getElementById("free-import-status");
if (navigator.clipboard?.readText) {{
  pasteButton.hidden = false;
  pasteButton.addEventListener("click", async () => {{
    if (!answer.value.trim()) {{
      try {{
        const text = await navigator.clipboard.readText();
        if (text.trim() && text.length <= answer.maxLength && !answer.value.trim()) {{
          answer.value = text;
          refreshPasteCopy();
          importStatus.textContent = "답변을 붙여넣었습니다.";
          answer.focus();
          return;
        }}
      }} catch (_) {{ /* Keep normal paste available if clipboard access is denied. */ }}
    }}
    answer.focus();
    importStatus.textContent = "답변 칸을 길게 누르거나 Ctrl+V로 붙여넣으세요.";
  }});
}}
const shortsChoice = importForm.elements.namedItem("include_shorts");
const importError = document.getElementById("free-import-error");
if (importError) importError.focus();
function updateFreePrompt(button) {{
  const prompt = document.getElementById(button.dataset.copy);
  if (!prompt) return;
  let value = prompt.dataset.basePrompt || prompt.textContent;
  prompt.dataset.basePrompt = value;
  if (shortsChoice.checked) value += "\\n\\n" + {json.dumps(_SHORTS_REQUEST, ensure_ascii=False)};
  prompt.textContent = value;
  return value;
}}
function updateFreePrompts() {{
  document.querySelectorAll("button.prepare-import").forEach((button) => updateFreePrompt(button));
}}
shortsChoice.addEventListener("change", updateFreePrompts);
updateFreePrompts();
const pasteCopy = document.getElementById("paste-copy");
let pasteTimer;
let pasteVersion = 0;
function refreshPasteCopy() {{
  const version = ++pasteVersion;
  clearTimeout(pasteTimer);
  pasteCopy.hidden = true;
  if (!answer.value.trim() && !importForm.elements.namedItem("blog_body").value.trim()) return;
  pasteTimer = setTimeout(async () => {{
    const form = new URLSearchParams(new FormData(importForm));
    form.set("copy_preview", "yes");
    try {{
      const response = await fetch(importForm.action, {{method: "POST", body: form}});
      const result = await response.json();
      if (version !== pasteVersion) return;
      if (!response.ok) {{
        importStatus.textContent = result.error;
        return;
      }}
      document.getElementById("paste-title").textContent = result.title;
      document.getElementById("paste-body").textContent = result.body;
      pasteCopy.querySelectorAll("button.copy").forEach(button => {{
        button.classList.remove("done");
        button.textContent = button.dataset.copy === "paste-title" ? "제목만 복사" : "본문만 복사(해시태그 포함)";
      }});
      pasteCopy.hidden = !result.title || !result.body;
      importStatus.textContent = "";
    }} catch (_) {{
      if (version === pasteVersion) importStatus.textContent = "미리보기를 불러오지 못했습니다. 원고 저장 후 복사해 주세요.";
    }}
  }}, 250);
}}
importForm.addEventListener("input", refreshPasteCopy);
if (answer.value.trim()) refreshPasteCopy();
importForm.addEventListener("submit", (event) => {{
  const combined = importForm.elements.namedItem("combined_body").value.trim();
  const separate = importForm.elements.namedItem("blog_body").value.trim() || importForm.elements.namedItem("shorts_body").value.trim();
  if (combined && separate) {{
    event.preventDefault();
    document.getElementById("free-import-status").textContent = "입력 방식이 겹칩니다. 답변 전체 또는 개별 입력 중 하나만 남겨 주세요. 입력한 내용은 그대로 유지했습니다.";
  }}
}});
async function copyText(text) {{
  try {{
    await navigator.clipboard.writeText(text);
    return true;
  }} catch (_) {{
    const area = document.createElement("textarea");
    area.value = text;
    document.body.appendChild(area);
    try {{
      area.select();
      return document.execCommand("copy");
    }} catch (_) {{
      return false;
    }} finally {{
      area.remove();
    }}
  }}
}}
document.addEventListener("click", async (event) => {{
  const checkButton = event.target.closest("button.check-candidate");
  if (checkButton) {{
    const checkPrompt = document.getElementById(checkButton.dataset.copy);
    if (!checkPrompt) return;
    const copied = copyText(checkPrompt.textContent);
    window.open("https://www.perplexity.ai/", "_blank", "noopener,noreferrer");
    if (!await copied) {{
      checkPrompt.closest("details").open = true;
      checkPrompt.scrollIntoView();
    }}
    return;
  }}
  const action = event.target.closest(".prompt-actions button");
  if (!action) return;
  const actions = action.closest(".prompt-actions");
  const button = actions.querySelector(".prepare-import");
  const title = actions.dataset.importTitle;
  const openPerplexity = action.classList.contains("open-perplexity");
  const status = actions.querySelector(".prompt-status");
  importForm.elements.namedItem("candidate_title").value = title;
  refreshPasteCopy();
  const sourceSettings = document.getElementById("free-import-source");
  if (sourceSettings) {{
    importForm.elements.namedItem("title").value = "";
    importForm.elements.namedItem("source_url").value = "";
    sourceSettings.open = false;
  }}
  const prompt = document.getElementById(button.dataset.copy);
  const copied = copyText(updateFreePrompt(button) || "");
  if (openPerplexity) {{
    window.open("https://www.perplexity.ai/", "_blank", "noopener,noreferrer");
  }}
  if (!await copied) {{
    status.textContent = "자동 복사가 제한되어 아래 요청문을 직접 복사해 주세요.";
    prompt.closest("details").open = true;
    prompt.scrollIntoView();
    return;
  }}
  status.textContent = "";
  importStatus.textContent = "요청문을 복사했습니다. " + title + " · 답변 전체를 아래 칸에 붙여 넣으세요.";
  if (blogSteps.length) {{
    window.location.hash = "free-import";
    revealLinkedSection();
  }} else {{
    document.getElementById("free-import").scrollIntoView();
  }}
}});
const restorePreview = document.getElementById("restore-preview-backup");
if (restorePreview) restorePreview.addEventListener("click", async () => {{
  const file = document.getElementById("preview-backup-file").files[0];
  const result = document.getElementById("preview-restore-result");
  if (!file || file.size > {_MAX_PREVIEW_BACKUP_BYTES}) {{
    result.textContent = "16MiB 이하의 초안 백업 파일을 선택하세요.";
    return;
  }}
  restorePreview.disabled = true;
  try {{
    const response = await fetch(restorePreview.dataset.merge === "yes" ? "/previews/restore?merge=1" : "/previews/restore", {{
      method: "POST", credentials: "same-origin",
      headers: {{ "Content-Type": "application/json" }}, body: file
    }});
    const payload = await response.json().catch(() => ({{}}));
    if (!response.ok) throw new Error(payload.error || "초안을 복구하지 못했습니다.");
    window.location.reload();
  }} catch (error) {{
    result.textContent = error.message;
    restorePreview.disabled = false;
  }}
}});
document.addEventListener("change", (event) => {{
  const option = event.target.closest("[data-blog-link-choice]");
  if (!option) return;
  const target = document.getElementById(option.dataset.blogLinkChoice);
  const link = target?.querySelector("[data-blog-link]");
  if (link) link.hidden = !option.checked;
  const button = option.closest(".preview, .draft").querySelector('button[data-copy="' + option.dataset.blogLinkChoice + '"]');
  if (button) {{
    button.classList.remove("done");
    button.textContent = button.classList.contains("blog-body-copy") ? "본문만 복사(해시태그 포함)" : "승인 당시 원고 복사";
  }}
}});
document.addEventListener("click", async (event) => {{
  const button = event.target.closest("button.copy");
  if (!button) return;
  const target = document.getElementById(button.dataset.copy);
  if (!target) return;
  let text = target.textContent;
  const hiddenLink = target.querySelector("[data-blog-link][hidden]");
  if (hiddenLink) {{
    const content = target.cloneNode(true);
    content.querySelector("[data-blog-link]").remove();
    text = content.textContent;
  }}
  const copied = await copyText(text);
  button.textContent = copied ? "복사 완료" : "텍스트를 직접 선택하세요";
  button.classList.toggle("done", copied);
  if (!copied && button.classList.contains("blog-body-copy")) {{
    const preview = target.closest("details");
    if (preview) preview.open = true;
    target.scrollIntoView({{block: "nearest"}});
  }}
}});
const uploadButton = document.getElementById("upload-media");
if (uploadButton) uploadButton.addEventListener("click", async () => {{
  const fileInput = document.getElementById("media-file");
  const result = document.getElementById("media-upload-result");
  const file = fileInput && fileInput.files && fileInput.files[0];
  if (!file) {{ result.textContent = "먼저 MP4 파일을 선택하세요."; return; }}
  if (!file.name.toLowerCase().endsWith(".mp4") || file.size > 100 * 1024 * 1024) {{
    result.textContent = "MP4 파일만 등록할 수 있으며 최대 크기는 100MB입니다."; return;
  }}
  uploadButton.disabled = true;
  result.textContent = "영상 파일을 안전하게 등록하고 있습니다...";
  try {{
    const response = await fetch("/media/assets/upload", {{
      method: "POST", credentials: "same-origin",
      headers: {{ "Content-Type": "video/mp4", "X-Asset-Filename": encodeURIComponent(file.name), "X-TAK-CSRF": "{_LOCAL_CSRF_TOKEN}" }},
      body: file
    }});
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "영상 등록에 실패했습니다.");
    result.textContent = "등록 완료: " + payload.filename + " · " + Math.round(payload.size_bytes / 1048576) + "MB. 페이지를 새로고침해 예약 화면에서 선택하세요.";
    fileInput.value = "";
  }} catch (error) {{
    result.textContent = error.message || "영상 등록에 실패했습니다.";
  }} finally {{
    uploadButton.disabled = false;
  }}
}});
</script></body></html>"""
    rendered_page = re.sub(
        r'(<form\b[^>]*\bmethod="post"[^>]*>)',
        lambda match: match.group(0) if "/shorts-distribution/" in match.group(0) else
        match.group(0) + f'<input type="hidden" name="_tak_csrf" value="{_LOCAL_CSRF_TOKEN}">',
        rendered_page, flags=re.IGNORECASE,
    )
    return _CSPNonceHTML(rendered_page, script_nonce)


def create_handler():
    sessions = web_login.BrowserSessions()

    class Handler(BaseHTTPRequestHandler):
        def _respond(
            self, body: str, status: int = 200, content_type: str = "text/html; charset=utf-8",
            *, cookie: str | list[str] = "", attachment: str = "", local_video: bool = False,
        ):
            security_policy = "default-src 'none'; frame-ancestors 'none'"
            if content_type.lower().startswith("text/html"):
                script_policy = "script-src 'none'"
                if isinstance(body, _CSPNonceHTML):
                    script_policy = f"script-src 'nonce-{body.nonce}'"
                security_policy = (
                    "default-src 'none'; base-uri 'none'; connect-src 'self'; "
                    "form-action 'self'; frame-ancestors 'none'; img-src 'self' data:; "
                    "object-src 'none'; " + script_policy + "; style-src 'unsafe-inline'"
                )
                if local_video:
                    security_policy += "; media-src 'self' blob:"
            encoded = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin" if content_type.lower().startswith("text/html") else "no-referrer")
            self.send_header("Content-Security-Policy", security_policy)
            self.send_header("Permissions-Policy", "camera=(), geolocation=(), microphone=()")
            if attachment:
                self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
            if isinstance(cookie, list):
                for value in cookie:
                    self.send_header("Set-Cookie", value)
            elif cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            if getattr(self, "command", "") != "HEAD":
                self.wfile.write(encoded)

        def _secure_login(self):
            return self.server.server_address[0] not in {"127.0.0.1", "localhost"} or bool(
                os.getenv("TAK_AUTO_PUBLIC_URL", "").startswith("https://"))

        def _login_cookie(self, name):
            prefix = "__Host-" if self._secure_login() else ""
            return _cookie_value(self.headers.get("Cookie", ""), f"{prefix}tak_{name}")

        def _login_page(self, destination="/", message="", status=200):
            nonce = secrets.token_urlsafe(32)
            if destination not in web_login.DESTINATIONS:
                destination = "/"
            self._respond(web_login.login_page(nonce, destination, message), status,
                          cookie=web_login.cookie("form", nonce, web_login.FORM_SECONDS, self._secure_login()))

        def _login(self):
            self.close_connection = True
            secure = self._secure_login()
            origin = self.headers.get("Origin", "")
            proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
            if (secure and proto != "https") or self.headers.get("Sec-Fetch-Site") == "cross-site" or (
                origin not in {"", "null"} and not _same_origin(
                    origin, self.headers.get("Host", ""), proto, os.getenv("TAK_AUTO_PUBLIC_URL", ""))
            ):
                self._respond("탁자동 로그인 화면에서 다시 시도해 주세요.", 403)
                return
            try:
                length = _request_body_content_length(self.headers)
                content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if not 0 < length <= 8192 or content_type != "application/x-www-form-urlencoded":
                    raise ValueError
                form = parse_qs(_read_utf8_request_body(self.rfile, length), max_num_fields=4,
                                keep_blank_values=True, errors="strict")
                if any(len(form.get(name, [])) != 1 for name in ("username", "password", "nonce", "next")):
                    raise ValueError
            except (ValueError, OverflowError):
                self._login_page(message="로그인 화면을 다시 열어 주세요.", status=400)
                return
            destination = form["next"][0]
            nonce = self._login_cookie("form")
            if not nonce or not hmac.compare_digest(nonce.encode(), form["nonce"][0].encode()):
                self._login_page(destination, "로그인 화면을 새로 열었습니다. 다시 입력해 주세요.", 403)
                return
            address = self.client_address[0]
            if secure:
                address = self.headers.get("X-Forwarded-For", address).split(",")[-1].strip()
            if not sessions.allow_attempt(address):
                self._login_page(destination, "잠시 후 다시 시도해 주세요.", 429)
                return
            username = os.getenv("TAK_WEB_USERNAME", "").strip()
            password = os.getenv("TAK_WEB_PASSWORD", "")
            if not _credentials_match(form["username"][0].strip(), form["password"][0], username, password):
                self._login_page(destination, "사용자 이름과 비밀번호를 확인해 주세요.", 403)
                return
            sessions.revoke(self._login_cookie("session"))
            token = sessions.issue(username, password)
            self._redirect(destination if destination in web_login.DESTINATIONS else "/",
                           cookie=web_login.cookie("session", token, web_login.SESSION_SECONDS, secure))

        def _require_auth(self):
            username = os.getenv("TAK_WEB_USERNAME", "").strip()
            password = os.getenv("TAK_WEB_PASSWORD", "")
            if not username and not password and self.server.server_address[0] in {"127.0.0.1", "localhost"}:
                return True
            session = self._login_cookie("session")
            # A browser may keep sending its cached Basic header after explicit logout.
            if session != "logged-out" and _basic_auth_valid(self.headers.get("Authorization", ""), username, password):
                return True
            if sessions.valid(session, username, password):
                return True
            if self.command == "GET" and "text/html" in self.headers.get("Accept", "").lower():
                path = urlparse(self.path).path
                self._redirect("/login?next=" + quote(path) if path in web_login.DESTINATIONS and path != "/" else "/login")
                return False
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="TAK AUTO", charset="UTF-8"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def _redirect(self, location: str, *, cookie: str = ""):
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _serve_media_asset(self, asset_id: str):
            try:
                query = parse_qs(urlparse(self.path).query)
                asset = _media_asset_store().resolve_signed(
                    asset_id,
                    query.get("expires", [""])[0],
                    query.get("signature", [""])[0],
                )
            except MediaAssetError:
                self._respond("유효하지 않거나 만료된 미디어 URL입니다.", 403, "text/plain; charset=utf-8")
                return
            self._send_media_asset(asset)

        def _backup_media_asset(self, asset_id: str):
            try:
                asset = _media_asset_store().get_asset(asset_id)
            except MediaAssetError:
                self._respond("백업할 MP4를 찾을 수 없습니다.", 404, "text/plain; charset=utf-8")
                return
            manifest = parse_qs(urlparse(self.path).query).get("manifest") == ["1"]
            self._send_media_asset(asset, backup=True, manifest=manifest)

        def _send_media_asset(self, asset, *, backup=False, manifest=False):
            try:
                with asset.path.open("rb") as handle:
                    size = os.fstat(handle.fileno()).st_size
                    digest = None
                    if backup:
                        try:
                            digest = hashlib.file_digest(handle, "sha256").hexdigest()
                        except OSError:
                            self._respond("MP4 원본을 읽을 수 없습니다.", 503, "text/plain; charset=utf-8")
                            return
                        recorded = asset.sha256
                        if size != asset.size_bytes or (recorded is not None and recorded != digest):
                            self._respond("MP4 원본의 무결성을 확인할 수 없습니다.", 409, "text/plain; charset=utf-8")
                            return
                        if manifest:
                            metadata = asset.to_public_dict()
                            metadata.update(sha256=digest, sha256_source=asset.sha256_source if recorded is not None else "current-file")
                            self._respond(
                                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                                content_type="application/json; charset=utf-8",
                                attachment=f"{asset.asset_id}.json",
                            )
                            return
                    self._stream_media_asset(handle, asset, size, backup_digest=digest)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except FileNotFoundError:
                self._respond("MP4 파일을 찾을 수 없습니다.", 404, "text/plain; charset=utf-8")

        def _stream_media_asset(self, handle, asset, size, *, backup_digest):
            backup = backup_digest is not None
            start, end = 0, size - 1
            status = 200
            range_header = self.headers.get("Range", "").strip()
            if range_header:
                try:
                    unit, value = range_header.split("=", 1)
                    if unit != "bytes" or "," in value:
                        raise ValueError("unsupported range")
                    first, last = value.split("-", 1)
                    if first:
                        start = int(first)
                        end = int(last) if last else size - 1
                    else:
                        suffix = int(last)
                        start = max(0, size - suffix)
                        end = size - 1
                    if start < 0 or start >= size or end < start:
                        raise ValueError("invalid range")
                    end = min(end, size - 1)
                    status = 206
                except (ValueError, TypeError):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    if backup:
                        self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            length = end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store" if backup else "public, max-age=300")
            self.send_header("X-Content-Type-Options", "nosniff")
            disposition = "inline; filename=video.mp4"
            if backup:
                self.send_header("X-Asset-SHA256", backup_digest)
                self.send_header("X-Asset-SHA256-Source", asset.sha256_source if asset.sha256 is not None else "current-file")
                disposition = f"attachment; filename={asset.asset_id}.mp4; filename*=UTF-8''{quote(asset.filename, safe='')}"
            self.send_header("Content-Disposition", disposition)
            self.send_header("Referrer-Policy", "no-referrer")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            handle.seek(start)
            remaining = length
            while remaining:
                chunk = handle.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

        def _start_oauth(self, platform: str):
            intl_language = platform.removeprefix("youtube-longform-") if platform.startswith("youtube-longform-") else ""
            if intl_language and intl_language not in longform_international_publish.ACTIVE_LANGUAGES:
                self._respond("지원하지 않는 외국어 채널입니다.", 404, "text/plain; charset=utf-8")
                return
            longform = platform == "youtube-longform" or bool(intl_language)
            if longform:
                platform = "youtube_shorts"
            direct = platform == "tiktok-direct"
            if direct:
                platform = "tiktok"
            if (platform == "tiktok" and not direct) or platform not in PROVIDERS:
                self._respond("지원하지 않는 SNS입니다.", 404, "text/plain; charset=utf-8")
                return
            try:
                if platform == "youtube_shorts":
                    connection_vault = (longform_international_publish.vault(intl_language) if intl_language
                                        else longform_publish.vault() if longform else _youtube_channel_vault())
                    connection_vault.get(platform)
                else:
                    _, storage_error = _read_oauth_connections()
                    if storage_error:
                        raise SocialOAuthError(storage_error)
                setup = setup_status(platform)
                if not setup["ready"]:
                    raise SocialOAuthError("웹 연결 설정이 필요합니다: " + ", ".join(str(x) for x in setup["missing"]))
                redirect = callback_uri(platform)
                verifier = secrets.token_urlsafe(64)[:96] if platform == "youtube_shorts" else ""
                purpose = "longform-intl:" + intl_language if intl_language else "longform" if longform else ""
                state, _ = OAUTH_FLOW_REGISTRY.create(platform, redirect, verifier=verifier, purpose=purpose)
                oauth_env = {**os.environ, "TAK_AUTO_YOUTUBE_VISIBILITY_EDIT": "true"} if longform else None
                url = SocialOAuthClient(environ=oauth_env).authorization_url(platform, redirect, state, verifier, tiktok_direct=direct)
                secure = _oauth_cookie_is_secure(platform)
                self._redirect(url, cookie=_oauth_cookie(f"tak_oauth_{platform}", state, secure=secure))
            except (SocialOAuthError, DocumentStoreError) as error:
                if platform == "youtube_shorts":
                    self._respond(build_callback_error_page(platform, str(error)), 400)
                else:
                    self._respond(_page(_read_json(TREND_PATH, {}), _load_drafts(_postgres_drafts())[1], str(error)), 400)

        def _finish_oauth(self, platform: str):
            if platform == "tiktok" and not _cookie_value(self.headers.get("Cookie", ""), "tak_oauth_tiktok"):
                self._respond("지원하지 않는 SNS입니다.", 404, "text/plain; charset=utf-8")
                return
            if platform in {"youtube_shorts", "tiktok"} and not self._require_auth():
                return
            cookie_platform = platform if platform in PROVIDERS else "invalid"
            cookie_name = f"tak_oauth_{cookie_platform}"
            secure = _oauth_cookie_is_secure(platform)
            clear_cookie = _oauth_cookie(cookie_name, "", secure=secure, clear=True)
            try:
                if platform not in PROVIDERS:
                    raise SocialOAuthError("지원하지 않는 SNS입니다.")
                query = parse_qs(urlparse(self.path).query)
                state = query.get("state", [""])[0]
                cookie_state = _cookie_value(self.headers.get("Cookie", ""), cookie_name)
                flow = OAUTH_FLOW_REGISTRY.consume(platform, state, cookie_state)
                if query.get("error"):
                    raise SocialOAuthError("SNS 로그인이 취소되었거나 권한 승인이 거부되었습니다.")
                code = query.get("code", [""])[0]
                result = SocialOAuthClient().complete(
                    platform, code, str(flow["redirect_uri"]), str(flow.get("verifier", "")), state=state,
                )
                if platform == "facebook":
                    choices = result.get("choices", [])
                    if not isinstance(choices, list) or not choices:
                        raise SocialOAuthError("연결할 Facebook 페이지가 없습니다.")
                    selection_id = _store_pending_facebook_choices(
                        choices, str(result.get("scopes", "")),
                    )
                    select_cookie = _oauth_cookie("tak_facebook_selection", selection_id, secure=secure)
                    self._respond(facebook_page_selection_page(selection_id, choices), cookie=[clear_cookie, select_cookie])
                    return
                if platform == "youtube_shorts" and str(flow.get("purpose", "")).startswith("longform-intl:"):
                    language = str(flow["purpose"]).removeprefix("longform-intl:")
                    longform_international_publish.save_connection(language, result)
                    self._redirect("/longform-review/international", cookie=clear_cookie)
                    return
                if platform == "youtube_shorts" and flow.get("purpose") == "longform":
                    if result["profile"].get("account_id") != longform_publish.CHANNEL_ID:
                        raise SocialOAuthError("인생의 후반전 - 삶의 지혜 채널이 아닙니다. 다른 채널의 연결 정보를 저장하지 않았습니다.")
                    scopes = str(result.get("scopes", "")).split()
                    if longform_publish.EDIT_SCOPE not in scopes or "https://www.googleapis.com/auth/youtube.upload" not in scopes:
                        raise SocialOAuthError("공개 게시·업로드 권한을 함께 승인해 주세요.")
                    longform_publish.vault().save(platform, result["tokens"], result["profile"], scopes=str(result["scopes"]))
                    self._redirect("/longform-review", cookie=clear_cookie)
                    return
                vault = _youtube_channel_vault() if platform == "youtube_shorts" else _oauth_vault()
                if platform == "tiktok":
                    if "video.publish" not in str(result["scopes"]).replace(",", " ").split():
                        raise SocialOAuthError("TikTok 직접 게시 권한을 승인해 주세요.")
                    previous = vault.get("tiktok")
                    if previous and previous["account_id"] != result["profile"]["account_id"]:
                        raise SocialOAuthError("기존 TikTok 계정과 다른 계정입니다.")
                vault.save(platform, result["tokens"], result["profile"], scopes=str(result.get("scopes", "")))
                destination = "/youtube-shorts" if platform == "youtube_shorts" else "/?connected=" + platform
                self._redirect(destination, cookie=clear_cookie)
            except (SocialOAuthError, DocumentStoreError, KeyError, TypeError, ValueError) as error:
                safe_message = str(error) if isinstance(error, (SocialOAuthError, DocumentStoreError)) else "SNS 연결 정보를 처리하지 못했습니다. 다시 연결하세요."
                self._respond(build_callback_error_page(platform, safe_message), 400, cookie=clear_cookie)

        def do_GET(self):
            try:
                self._dispatch_get()
            except QueueStoreError as error:
                self._respond(str(error), 503, "text/plain; charset=utf-8")

        def do_HEAD(self):
            path = urlparse(self.path).path
            if path.startswith("/longform-review/international-video/"):
                self._serve_international_video(path)
            elif path.startswith("/longform-review/video/"):
                self._serve_longform_video(path)
            elif path.startswith("/media/assets/"):
                self._serve_media_asset(path.removeprefix("/media/assets/"))
            elif path.startswith("/media/covers/"):
                self._serve_shorts_cover(path.removeprefix("/media/covers/"), signed=True)
            else:
                self._respond("지원하지 않는 요청입니다.", 405)

        def _dispatch_get(self):
            if self.path == "/health":
                local_bind = self.server.server_address[0] in {"127.0.0.1", "::1", "localhost"}
                self._respond(json.dumps(_health_payload(local_bind=local_bind)), content_type="application/json; charset=utf-8")
                return
            request_path = urlparse(self.path).path
            if request_path == "/login":
                self._login_page(parse_qs(urlparse(self.path).query).get("next", ["/"])[0])
                return
            if request_path == "/internal/longform-international/pending":
                self._handle_international_render(False)
                return
            if request_path == "/longform-review/international":
                self._international_page()
                return
            if request_path.startswith("/longform-review/international-video/"):
                self._serve_international_video(request_path)
                return
            if request_path == "/internal/longform/pending":
                self._handle_longform_render(False)
                return
            if request_path.startswith("/longform-review/thumbnail/"):
                if not self._require_auth():
                    return
                parts = request_path.removeprefix("/longform-review/thumbnail/").split("/")
                if len(parts) != 2 or any(not re.fullmatch(r"[0-9]{1,6}", p) for p in parts):
                    self._respond("Not found", 404, "text/plain")
                    return
                episode, revision = map(int, parts)
                store = longform_publish.store()
                item = next((r for r in store.read("longform_review", [])
                             if r["episode"] == episode and r["revision"] == revision), None)
                image = store.thumbnail(item) if item and item.get("thumbnail_url") else None
                if not image:
                    self._respond("Not found", 404, "text/plain")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(image)))
                self.send_header("Cache-Control", "private, no-store")
                self.end_headers()
                self.wfile.write(image)
                return
            if request_path.startswith("/longform-review/video/"):
                self._serve_longform_video(request_path)
                return
            if request_path == "/internal/daily-news/review-status":
                self._handle_scheduled_news_status()
                return
            media_prefix = "/media/assets/"
            if request_path.startswith(media_prefix):
                self._serve_media_asset(request_path[len(media_prefix):])
                return
            if request_path.startswith("/media/covers/"):
                self._serve_shorts_cover(request_path.removeprefix("/media/covers/"), signed=True)
                return
            callback_prefix = "/connections/oauth/callback/"
            if request_path.startswith(callback_prefix):
                self._finish_oauth(request_path[len(callback_prefix):])
                return
            if request_path in POLICY_PAGES:
                self._respond(policy_page(request_path))
                return
            if not self._require_auth():
                return
            if request_path == "/longform-review":
                try:
                    self._respond(longform_review.page(_read_json(LONGFORM_REVIEW_PATH, []), _LOCAL_CSRF_TOKEN, auto_mode=True, connected=longform_publish.connected()))
                except (DocumentStoreError, OSError, ValueError):
                    self._respond(longform_review.page([], _LOCAL_CSRF_TOKEN, "검수 저장소를 열 수 없습니다. 저장소 설정을 확인하세요."), 503)
                return
            if request_path == "/shorts-distribution":
                self._shorts_distribution_selection()
                return
            if request_path.startswith("/shorts-distribution/cover/"):
                self._serve_shorts_cover(request_path.removeprefix("/shorts-distribution/cover/"), signed=False)
                return
            if request_path.startswith("/shorts-distribution/media/"):
                try:
                    asset = _media_asset_store().get_asset(request_path.rsplit("/", 1)[-1])
                except MediaAssetError:
                    self._respond("검토 영상을 찾을 수 없습니다.", 404)
                    return
                self._send_media_asset(asset)
                return
            if request_path == "/youtube-shorts":
                self._respond(_youtube_shorts_page(), local_video=True)
                return
            if request_path in {"/queue/diagnostics", "/queue/diagnostics.json"}:
                backend = queue_backend(os.environ)
                if backend == "file":
                    diagnostic = audit_queue_file(QUEUE_PATH)
                else:
                    diagnostic = audit_queue_snapshot(open_publishing_queue(QUEUE_PATH).snapshot())
                if request_path.endswith(".json"):
                    self._respond(json.dumps(diagnostic, ensure_ascii=False), content_type="application/json; charset=utf-8")
                else:
                    self._respond(queue_audit_page(diagnostic))
                return
            backup_prefix = "/media/backup/"
            if request_path.startswith(backup_prefix):
                self._backup_media_asset(request_path[len(backup_prefix):])
                return
            if request_path == "/previews/backup":
                try:
                    store = _postgres_drafts()
                    if store is not None:
                        backup = store.read()[1]
                    elif (
                        _content_document_key(PREVIEW_PATH) is not None
                        and os.getenv("TAK_AUTO_DATA_BACKEND", "file").strip().lower() == "postgres"
                    ):
                        backup = _encode_drafts(_read_json(PREVIEW_PATH, []))
                    else:
                        backup = _read_preview_backup(PREVIEW_PATH)
                except FileNotFoundError:
                    self._respond("백업할 초안 파일이 없습니다.", 404, "text/plain; charset=utf-8")
                except ValueError as error:
                    self._respond(str(error), 409, "text/plain; charset=utf-8")
                except OSError:
                    self._respond("초안 백업을 읽을 수 없습니다.", 503, "text/plain; charset=utf-8")
                else:
                    self._respond(
                        backup, content_type="application/json; charset=utf-8",
                        attachment="tak_auto_content_previews.json",
                    )
                return
            if request_path == "/news-brief/final.json":
                report = _read_json(TREND_PATH, {})
                finalized = (report.get("daily_brief") or {}).get("finalized")
                if not isinstance(finalized, dict) or not finalized.get("entries") or finalized.get("date") != datetime.now(KST).date().isoformat():
                    self._respond("확정된 뉴스 요약이 없습니다.", 404, "text/plain; charset=utf-8")
                else:
                    self._respond(
                        json.dumps(finalized, ensure_ascii=False, indent=2) + "\n",
                        content_type="application/json; charset=utf-8",
                        attachment="tak_auto_daily_news_brief.json",
                    )
                return
            if request_path == "/news-brief/shorts-plan.json":
                report = _read_json(TREND_PATH, {})
                finalized = (report.get("daily_brief") or {}).get("finalized")
                try:
                    storyboard = build_news_digest_storyboard(finalized, today=datetime.now(KST).date())
                except NewsDigestPlanError:
                    self._respond("오늘 확정한 뉴스 요약이 없습니다.", 404, "text/plain; charset=utf-8")
                else:
                    self._respond(
                        json.dumps(storyboard, ensure_ascii=False, indent=2) + "\n",
                        content_type="application/json; charset=utf-8",
                        attachment="tak_auto_news_shorts_storyboard.json",
                    )
                return
            oauth_prefix = "/connections/oauth/"
            if request_path.startswith(oauth_prefix):
                self._start_oauth(request_path[len(oauth_prefix):])
                return
            report = _read_json(TREND_PATH, {})
            previews = _load_drafts(_postgres_drafts())[1]
            try:
                queue_snapshot = open_publishing_queue(QUEUE_PATH).snapshot()
            except (QueueError, OSError, UnicodeDecodeError):
                if queue_backend(os.environ) != "file":
                    raise
                self._respond(queue_audit_page(audit_queue_file(QUEUE_PATH)), 503)
                return
            diagnostic = audit_queue_snapshot(queue_snapshot)
            if diagnostic["status"] == "blocked":
                self._respond(queue_audit_page(diagnostic), 503)
                return
            self._respond(_page(report, previews, queue_snapshot=queue_snapshot,
                                distribution_configs=self._shorts_distribution_configs()), local_video=True)

        def do_POST(self):
            try:
                self._dispatch_post()
            except QueueStoreError as error:
                self._respond(str(error), 503, "text/plain; charset=utf-8")

        def _dispatch_post(self):
            # Serialize state-changing form requests so read-modify-write flows
            # cannot overwrite each other's JSON snapshots. Large media uploads
            # use their own asset-store path and do not hold this lock.
            global _AI_PROVIDER_ACTION_IN_FLIGHT
            request_path = urlparse(self.path).path
            if request_path == "/login":
                self._login()
                return
            if request_path == "/logout":
                self.close_connection = True
                if not self._validate_post_security():
                    return
                if not hasattr(self, "_prefetched_form_body") and not self._valid_page_csrf_token():
                    self._respond("탁자동 화면에서 다시 시도해 주세요.", 403)
                    return
                sessions.revoke(self._login_cookie("session"))
                self._redirect("/login", cookie=web_login.cookie(
                    "session", "logged-out", web_login.SESSION_SECONDS, self._secure_login()))
                return
            if request_path == "/internal/longform-international/prepare":
                self._handle_international_render(True)
                return
            if request_path == "/internal/longform/prepare":
                self._handle_longform_render(True)
                return
            if request_path in {"/longform-review/register", "/longform-review/decision"}:
                self._handle_longform_review(request_path)
                return
            if request_path in {"/shorts-distribution/review", "/shorts-distribution/approve"}:
                self._handle_shorts_distribution(request_path.endswith("/approve"))
                return
            if request_path == "/shorts-distribution/cover-upload":
                self._upload_shorts_cover()
                return
            if request_path == "/internal/daily-news/upload":
                self.close_connection = True
                self._respond('{"error":"Automatic publishing is retired; use the review preparation endpoint."}',
                              410, "application/json; charset=utf-8")
                return
            if request_path == "/internal/daily-news/prepare":
                self._handle_scheduled_news_prepare()
                return
            if request_path in {"/youtube-shorts/review", "/youtube-shorts/approve"}:
                self._handle_youtube_shorts(request_path == "/youtube-shorts/approve")
                return
            if request_path == "/media/assets/upload":
                self._do_post_impl()
                return
            if self.path in {"/discover", "/generate", "/editorial/revise", "/scout/refresh", "/scout/perplexity"}:
                if not self._validate_post_security():
                    return
                with _AI_PROVIDER_ACTION_LOCK:
                    if _AI_PROVIDER_ACTION_IN_FLIGHT:
                        action_in_flight = True
                    else:
                        _AI_PROVIDER_ACTION_IN_FLIGHT = True
                        action_in_flight = False
                if action_in_flight:
                    self.close_connection = True
                    report = _read_json(TREND_PATH, {})
                    previews = _load_drafts(_postgres_drafts())[1]
                    self._respond(
                        _page(
                            report, previews,
                            "다른 AI 요청이 진행 중입니다. 완료된 뒤 다시 시도하세요.",
                            open_publishing_queue(QUEUE_PATH).snapshot(),
                        ),
                        429,
                    )
                    return
                try:
                    with STATE_MUTATION_LOCK:
                        self._do_post_impl(request_security_checked=True)
                finally:
                    with _AI_PROVIDER_ACTION_LOCK:
                        _AI_PROVIDER_ACTION_IN_FLIGHT = False
                return
            with STATE_MUTATION_LOCK:
                self._do_post_impl()

        def _longform_store(self):
            from content_engine.longform_media import LongformMediaStore
            if os.getenv("TAK_AUTO_DATA_BACKEND", "file").strip().lower() != "postgres":
                raise DocumentStoreError("Private Postgres storage required")
            return LongformMediaStore(os.getenv("TAK_AUTO_DATA_DSN", "") or os.getenv("TAK_AUTO_QUEUE_DSN", ""),
                                      ssl_root_cert=os.getenv("TAK_AUTO_DATA_SSL_ROOT_CERT", "") or os.getenv("TAK_AUTO_QUEUE_SSL_ROOT_CERT", "") or "system")

        def _handle_longform_render(self, upload):
            from content_engine import longform_media as media
            def response(payload, status=200):
                self._respond(json.dumps(payload, ensure_ascii=False), status, "application/json; charset=utf-8")
            self.close_connection = True
            if not media.authorize(self.headers.get("Authorization", "")):
                response({"error": "Workflow authorization required"}, 403)
                return
            try:
                store = self._longform_store()
                if not upload:
                    response(media.pending(store.read("longform_review", [])))
                    return
                if self.headers.get("Content-Type") != "application/octet-stream":
                    response({"error": "Binary upload required"}, 415)
                    return
                self.connection.settimeout(120)
                meta, video = media.read_upload(self.rfile, _request_body_content_length(self.headers))
                with STATE_MUTATION_LOCK:
                    result = store.save(meta, video)
                response(result, 200 if result["status"] == "review_ready" else 409)
            except (ValueError, UnicodeError):
                response({"error": "Invalid render package"}, 400)
            except (DocumentStoreError, OSError):
                response({"error": "Private render storage unavailable"}, 503)

        def _international_store(self):
            from content_engine.longform_international import InternationalStore
            if os.getenv("TAK_AUTO_DATA_BACKEND", "file").strip().lower() != "postgres":
                raise DocumentStoreError("Private Postgres storage required")
            return InternationalStore(os.getenv("TAK_AUTO_DATA_DSN", "") or os.getenv("TAK_AUTO_QUEUE_DSN", ""),
                                      ssl_root_cert=os.getenv("TAK_AUTO_DATA_SSL_ROOT_CERT", "") or os.getenv("TAK_AUTO_QUEUE_SSL_ROOT_CERT", "") or "system")

        def _handle_international_render(self, upload):
            from content_engine import longform_international as media
            def response(payload, status=200):
                self._respond(json.dumps(payload, ensure_ascii=False), status, "application/json; charset=utf-8")
            self.close_connection = True
            if not media.authorize(self.headers.get("Authorization", "")):
                response({"error":"Workflow authorization required"},403)
                return
            try:
                params=parse_qs(urlparse(self.path).query, max_num_fields=4)
                values=params.get("language", [])
                if len(values)!=1 or values[0] not in media.LANGS:
                    raise ValueError("Invalid language")
                language=values[0]
                store=self._international_store()
                if not upload:
                    response(store.pending(language))
                    return
                if self.headers.get("Content-Type")!="application/octet-stream":
                    response({"error":"Binary upload required"},415)
                    return
                self.connection.settimeout(120)
                meta,video=media.read_upload(self.rfile,_request_body_content_length(self.headers),language)
                with STATE_MUTATION_LOCK:
                    result=store.save(meta,video)
                response(result,200 if result["status"]=="review_ready" else 409)
            except (ValueError,UnicodeError):
                response({"error":"Invalid render package"},400)
            except (DocumentStoreError,OSError):
                response({"error":"Private render storage unavailable"},503)

        def _international_page(self):
            if not self._require_auth():
                return
            from content_engine import longform_dashboard
            try:
                rows, total = self._international_store().dashboard_snapshot()
            except (DocumentStoreError, OSError, ValueError):
                self._respond("비공개 영상 저장소에 접근할 수 없습니다.",503,"text/plain; charset=utf-8")
                return
            # Read public statistics only, using the already-authorized Korean read grant.
            # This does not bind or authorize publication to any foreign channel.
            metrics, error = longform_dashboard.cached_metrics(
                rows, lambda: longform_publish.client()._get_access_token())
            connections = {language: longform_international_publish.connected(language)
                           for language in longform_international_publish.ACTIVE_LANGUAGES}
            states = longform_international_publish.publication_status(rows)
            self._respond(longform_dashboard.render(rows, total, metrics, error,
                                                    connections=connections, publication_states=states),
                          200, "text/html; charset=utf-8")

        def _serve_international_video(self,path):
            from content_engine import longform_international as intl
            from content_engine import longform_media as media
            if not self._require_auth():
                return
            try:
                parts=path.removeprefix("/longform-review/international-video/").split("/")
                if len(parts)!=3 or parts[0] not in intl.LANGS or any(not p.isascii() or not p.isdecimal() or len(p)>6 for p in parts[1:]):
                    self._respond("Not found",404,"text/plain")
                    return
                language=parts[0]
                episode,revision=map(int,parts[1:])
                store=self._international_store()
                size=store.size(language,episode,revision)
                if not size:
                    self._respond("Not found",404,"text/plain")
                    return
                try:
                    start,end,partial=media.byte_range(self.headers.get("Range",""),size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range",f"bytes */{size}")
                    self.send_header("Content-Length","0")
                    self.end_headers()
                    return
                length=end-start+1
                data=None if self.command=="HEAD" else store.read_range(language,episode,revision,start,length)
                if self.command!="HEAD" and (data is None or len(data)!=length):
                    self._respond("Video unavailable",503,"text/plain")
                    return
            except (DocumentStoreError,OSError):
                self._respond("Video unavailable",503,"text/plain")
                return
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type","video/mp4")
            self.send_header("Content-Length",str(length))
            self.send_header("Accept-Ranges","bytes")
            if partial:
                self.send_header("Content-Range",f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control","private, no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Referrer-Policy","no-referrer")
            download=urlparse(self.path).query=="download=1"
            disposition="attachment" if download else "inline"
            self.send_header("Content-Disposition",f'{disposition}; filename="longform-{language}-{episode}-{revision}.mp4"')
            self.end_headers()
            if data is not None:
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

        def _serve_longform_video(self, path):
            from content_engine import longform_media as media
            if not self._require_auth():
                return
            try:
                parts = path.removeprefix("/longform-review/video/").split("/")
                if len(parts) != 2 or any(not p.isascii() or not p.isdecimal() or len(p) > 6 for p in parts):
                    self._respond("Not found", 404, "text/plain")
                    return
                episode, revision = map(int, parts)
                store = self._longform_store()
                size = store.size(episode, revision)
                if not size:
                    self._respond("Not found", 404, "text/plain")
                    return
                try:
                    start, end, partial = media.byte_range(self.headers.get("Range", ""), size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                length = end - start + 1
                data = None if self.command == "HEAD" else store.read_range(episode, revision, start, length)
                if self.command != "HEAD" and (data is None or len(data) != length):
                    self._respond("Video unavailable", 503, "text/plain")
                    return
            except (DocumentStoreError, OSError):
                self._respond("Video unavailable", 503, "text/plain")
                return
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Disposition", f'inline; filename="longform-{episode}-{revision}.mp4"')
            self.end_headers()
            if data is not None:
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

        def _handle_longform_review(self, path):
            if not self._require_auth():
                return
            origin = self.headers.get("Origin", "")
            if origin and not _same_origin(origin, self.headers.get("Host", ""), self.headers.get("X-Forwarded-Proto", "http"), os.getenv("TAK_AUTO_PUBLIC_URL", "")):
                self._respond("동일한 탁자동 화면에서 다시 시도하세요.", 403)
                return
            try:
                size = _request_body_content_length(self.headers)
                if not 0 < size <= 1_500_000:
                    raise ValueError("제작 패키지 크기 제한을 초과했습니다.")
                form = parse_qs(_read_utf8_request_body(self.rfile, size), keep_blank_values=True)
                def field(name):
                    return form.get(name, [""])[0]
                if not hmac.compare_digest(field("_tak_csrf").encode(), _LOCAL_CSRF_TOKEN.encode()):
                    self._respond("검수 화면을 새로 열어 주세요.", 403)
                    return
                def transform(records):
                    if path.endswith("/register"):
                        return longform_review.register(records, field("package"))
                    action = field("status")
                    episode, revision = int(field("episode")), int(field("revision"))
                    if action == "approve_publish":
                        return longform_publish.approve(records, episode, revision, field("note"))
                    if action in {"approved", "published"} and os.getenv("TAK_AUTO_DATA_BACKEND", "").lower() == "postgres":
                        raise ValueError("검수실을 새로고침한 뒤 승인 및 공개 게시 버튼을 확인하세요.")
                    return longform_review.review(records, episode, revision, action, field("note"), field("published_url"))
                with STATE_MUTATION_LOCK:
                    if os.getenv("TAK_AUTO_DATA_BACKEND", "").lower() == "postgres":
                        longform_publish.store().mutate(transform)
                    else:
                        if field("status") == "approve_publish":
                            raise ValueError("비공개 게시 저장소가 필요합니다.")
                        _write_json(LONGFORM_REVIEW_PATH, transform(_read_json(LONGFORM_REVIEW_PATH, [])))
                self._redirect("/longform-review")
            except ValueError as error:
                try:
                    records = _read_json(LONGFORM_REVIEW_PATH, [])
                except (DocumentStoreError, OSError, ValueError):
                    records = []
                self._respond(longform_review.page(records, _LOCAL_CSRF_TOKEN, str(error), auto_mode=True, connected=longform_publish.connected()), 400)
            except (DocumentStoreError, OSError):
                self._respond(longform_review.page([], _LOCAL_CSRF_TOKEN, "검수 저장에 실패했습니다. 다시 시도하세요."), 503)

        def _validate_post_security(self) -> bool:
            if not self._require_auth():
                return False
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin", "")
            forwarded_proto = self.headers.get("X-Forwarded-Proto", "http")
            public_url = os.getenv("TAK_AUTO_PUBLIC_URL", "")
            if not _same_origin(origin, host, forwarded_proto, public_url):
                import_request = self.path == "/perplexity/import"
                upload_paths = {"/media/assets/upload", "/shorts-distribution/cover-upload",
                                "/shorts-distribution/review", "/shorts-distribution/approve"}
                if origin == "null" or (not origin and (import_request or self.path in upload_paths)):
                    if self._valid_page_csrf_token():
                        return True
                    if import_request:
                        form = parse_qs(getattr(self, "_prefetched_form_body", ""), keep_blank_values=True)
                        self._respond(_page(
                            _read_json(TREND_PATH, {}), _load_drafts(_postgres_drafts())[1],
                            "저장 화면을 다시 준비했습니다. 아래에서 원고 저장을 한 번 더 눌러 주세요.",
                            import_values=form,
                        ), 403)
                        return False
                self._respond(_page(_read_json(TREND_PATH, {}), [], "탁자동 화면에서 다시 시도해 주세요."), 403)
                return False
            return True

        def _valid_page_csrf_token(self) -> bool:
            header_token = self.headers.get("X-TAK-CSRF", "")
            if header_token and hmac.compare_digest(header_token.encode(), _LOCAL_CSRF_TOKEN.encode()):
                return True
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
                return False
            try:
                length = _request_body_content_length(self.headers)
                if length <= 0 or length > 160_000:
                    return False
                body = _read_utf8_request_body(self.rfile, length)
            except (ValueError, OverflowError):
                return False
            self._prefetched_form_body = body
            token = parse_qs(body).get("_tak_csrf", [""])[0]
            return bool(token) and hmac.compare_digest(token.encode(), _LOCAL_CSRF_TOKEN.encode())
        def _shorts_distribution_configs(self):
            from content_engine import buffer_tiktok
            from content_engine.shorts_distribution import PUBLIC_PLATFORMS, review_targets

            connections, _ = _read_oauth_connections()
            try:
                youtube = _youtube_channel_vault().get("youtube_shorts")
            except (SocialOAuthError, DocumentStoreError, ValueError):
                youtube = None
            if youtube and youtube.get("refresh_token"):
                connections["youtube_shorts"] = youtube
            targets = review_targets(connections)
            configs = {key: row for key, row in targets.items() if key in PUBLIC_PLATFORMS or row.get("direct")}
            try:
                _, channel = buffer_tiktok.connection(DATA_DIR)
            except (buffer_tiktok.BufferError, SocialOAuthError, DocumentStoreError, ValueError):
                channel = None
            if channel:
                account = configs.setdefault("tiktok", {"id": "buffer:" + channel["channel"],
                                                         "name": "@" + channel["username"]})
                account["buffer"] = channel
            return configs

        def _shorts_distribution_response(self, body, *, status=200):
            from content_engine.shorts_distribution_page import page

            nonce = secrets.token_urlsafe(18)
            rendered = page(body, nonce=nonce)
            self._respond(_CSPNonceHTML(rendered, nonce), status, local_video=True)

        def _shorts_distribution_selection(self, message="", status=200):
            from content_engine.shorts_distribution_page import selection

            body = selection(_list_media_assets(), self._shorts_distribution_configs(), _LOCAL_CSRF_TOKEN, message,
                             daily_news=_today_news_review())
            self._shorts_distribution_response(body, status=status)

        def _serve_shorts_cover(self, path, *, signed):
            try:
                asset_id, cover_file = path.split("/")
                if not cover_file.endswith(".jpg"):
                    raise ValueError
                cover_id = cover_file.removesuffix(".jpg")
                if not re.fullmatch(r"[0-9a-f]{64}", cover_id):
                    raise ValueError
                store = _media_asset_store()
                if signed:
                    params = parse_qs(urlparse(self.path).query)
                    data = store.resolve_signed(asset_id, params.get("expires", [""])[0],
                                                params.get("signature", [""])[0], cover_id=cover_id)
                else:
                    data = store.cover_bytes(asset_id, cover_id)
            except (ValueError, OSError):
                self._respond("썸네일을 찾을 수 없습니다.", 404)
                return
            self._respond(data, content_type="image/jpeg")

        def _upload_shorts_cover(self):
            self.close_connection = True
            if not self._validate_post_security():
                return
            content_type = "application/json; charset=utf-8"
            if not hmac.compare_digest(self.headers.get("X-TAK-CSRF", "").encode(), _LOCAL_CSRF_TOKEN.encode()):
                self._respond('{"error":"검토 화면을 다시 열어 주세요."}', 403, content_type)
                return
            try:
                length = _request_body_content_length(self.headers)
                if not 0 < length <= MAX_COVER_BYTES:
                    raise MediaAssetError("썸네일은 2MB 이하 JPG 또는 PNG를 선택하세요.")
                data = self.rfile.read(length)
                if len(data) != length:
                    raise MediaAssetError("썸네일 업로드가 완료되지 않았습니다.")
                cover_id = _media_asset_store().save_cover(self.headers.get("X-Asset-ID", ""), data)
            except (ValueError, SyntaxError) as error:
                message = str(error) if isinstance(error, MediaAssetError) else "썸네일 이미지를 확인하세요."
                self._respond(json.dumps({"error": message}), 400, content_type)
            except OSError:
                self._respond('{"error":"썸네일을 저장하지 못했습니다."}', 507, content_type)
            else:
                self._respond(json.dumps({"cover_id": cover_id}), 200, content_type)

        def _handle_shorts_distribution(self, approve):
            from shutil import copyfile
            from content_engine import buffer_tiktok
            from content_engine.shorts_distribution import (
                approve_tiktok, check_tiktok_direct, dispatch_review, manual_tiktok_key, open_review, prepare_review,
                read_receipts, retry_youtube_cover, tiktok_review,
            )
            from content_engine.shorts_distribution_page import confirmation, receipt
            from scripts.review_and_send_short import digest

            if not self._validate_post_security():
                return
            self.close_connection = True
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type == "application/json":
                if not hmac.compare_digest(self.headers.get("X-TAK-CSRF", "").encode(), _LOCAL_CSRF_TOKEN.encode()):
                    self._respond("검토 화면을 다시 열어 주세요.", 403)
                    return
                try:
                    length = _request_body_content_length(self.headers)
                    if not 0 < length <= 32_000:
                        raise ValueError
                    form = json.loads(_read_utf8_request_body(self.rfile, length))
                    if not isinstance(form, dict) or any(
                        not isinstance(values, list) or any(not isinstance(value, str) for value in values)
                        for values in form.values()
                    ):
                        raise ValueError
                except (ValueError, OverflowError):
                    self._shorts_distribution_selection("검토 요청을 읽을 수 없습니다.", 400)
                    return
            else:
                if not hasattr(self, "_prefetched_form_body") and not self._valid_page_csrf_token():
                    self._respond("검토 화면을 다시 열어 주세요.", 403)
                    return
                form = parse_qs(getattr(self, "_prefetched_form_body", ""))
                if form.get("_tak_csrf") != [_LOCAL_CSRF_TOKEN]:
                    self._respond("검토 화면을 다시 열어 주세요.", 403)
                    return
            configs = self._shorts_distribution_configs()

            def field(name):
                return form.get(name, [""])[0]

            def verified_cover(asset):
                cover_id = field("cover_id")
                if cover_id:
                    _media_asset_store().cover_bytes(asset.asset_id, cover_id)
                return cover_id

            try:
                if not approve:
                    mode = field("mode") or "selected"
                    if mode == "check_receipts":
                        asset = _media_asset_store().get_asset(field("asset"))
                        results = read_receipts(asset, configs, _youtube_channel_vault().store, data_dir=DATA_DIR)
                        self._shorts_distribution_response(receipt(results, filename=asset.filename))
                        return
                    if mode == "buffer_connect":
                        if form.get("buffer_confirm") != ["yes"] or len(form.get("buffer_key", [])) != 1:
                            raise ValueError("Buffer 연결 계정과 API 키를 확인하세요.")
                        username = field("buffer_username").strip().lstrip("@").lower()
                        if configs.get("tiktok", {}).get("direct"):
                            from content_engine.shorts_distribution import TikTokClient, linked
                            account = configs["tiktok"]["id"]
                            token = linked("tiktok", "video.publish", account, data_dir=DATA_DIR)
                            creator = TikTokClient(token["access_token"], account).creator_info()
                            if username != str(creator.get("creator_username", "")).lower():
                                raise ValueError("탁자동에 연결한 TikTok 계정과 사용자 이름이 다릅니다.")
                        channel = buffer_tiktok.connect(DATA_DIR, field("buffer_key").strip(), username)
                        self._shorts_distribution_selection("TikTok @" + channel["username"] + " · Buffer 연결 완료")
                        return
                    if mode == "daily_public":
                        daily = _today_news_review()
                        if not daily or daily["asset_id"] != field("asset"):
                            raise ValueError("오늘 날짜의 뉴스 쇼츠를 다시 불러오세요.")
                        asset = _media_asset_store().get_asset(daily["asset_id"])
                        draft, ticket = prepare_review(
                            asset, [], configs, daily["title"], daily["caption"],
                            _LOCAL_CSRF_TOKEN.encode(), mode="daily_public", cover_id=verified_cover(asset),
                        )
                        self._shorts_distribution_response(confirmation(draft, ticket, _LOCAL_CSRF_TOKEN))
                        return
                    selected = form.get("target", [])
                    if mode not in {"selected", "public", "public_selected", "tiktok_record"} or (
                            "tiktok" in selected and mode not in {"public_selected", "tiktok_record"}):
                        raise ValueError("현재 쇼츠 게시 화면에서 지원하는 채널을 선택하세요.")
                    asset = _media_asset_store().get_asset(field("asset"))
                    direct = None
                    if mode == "public_selected" and "tiktok" in selected:
                        if _youtube_channel_vault().store.read_upload(manual_tiktok_key(digest(asset.path))):
                            raise ValueError("이미 TikTok에 등록된 영상입니다. TikTok을 선택 해제하세요.")
                        direct = tiktok_review(asset, configs.get("tiktok", {}), data_dir=DATA_DIR)
                    if len(form.get("scheduled_local", [])) > 1:
                        raise ValueError("예약 시간은 하나만 선택하세요.")
                    draft, ticket = prepare_review(
                        asset, selected, configs, field("title").strip(),
                        field("caption").strip(), _LOCAL_CSRF_TOKEN.encode(), mode=mode, cover_id=verified_cover(asset),
                        direct=direct, manual_url=field("manual_url").strip(),
                        scheduled_local=field("scheduled_local"),
                    )
                    self._shorts_distribution_response(confirmation(draft, ticket, _LOCAL_CSRF_TOKEN))
                    return
                cover_retry = field("mode") == "retry_youtube_cover"
                status_only = field("mode") in {"check_tiktok_direct", "check_instagram"}
                if not cover_retry and not status_only and form.get("confirm") != ["yes"]:
                    raise ValueError("계정과 공개 범위를 확인하고 승인 체크박스를 선택하세요.")
                draft = open_review(field("ticket"), _LOCAL_CSRF_TOKEN.encode(), configs)
                if field("mode") in {"retry_instagram", "check_instagram"}:
                    if "instagram" not in draft["targets"]:
                        raise ValueError("Instagram 게시를 승인한 영상만 다시 시도할 수 있습니다.")
                    if status_only:
                        asset = _media_asset_store().get_asset(draft["asset_id"])
                        if digest(asset.path) != draft["sha256"]:
                            raise ValueError("검토 이후 영상이 변경됐습니다. 다시 검토하세요.")
                        results = read_receipts(asset, {"instagram": configs["instagram"]},
                                                _youtube_channel_vault().store, data_dir=DATA_DIR)
                        self._shorts_distribution_response(receipt(results, ticket=field("ticket"), csrf=_LOCAL_CSRF_TOKEN))
                        return
                    draft = {**draft, "mode": "public_selected",
                             "targets": {"instagram": draft["targets"]["instagram"]},
                             "accounts": {"instagram": draft["accounts"]["instagram"]}}
                if status_only:
                    result = check_tiktok_direct(draft, _youtube_channel_vault().store, data_dir=DATA_DIR)
                    self._shorts_distribution_response(receipt({"tiktok": result}, ticket=field("ticket"), csrf=_LOCAL_CSRF_TOKEN))
                    return
                if "tiktok" in draft["targets"]:
                    approve_tiktok(draft, form)
                if cover_retry:
                    results = retry_youtube_cover(draft, _media_asset_store(), _youtube_channel_vault().store)
                    self._shorts_distribution_response(receipt(results, ticket=field("ticket"), csrf=_LOCAL_CSRF_TOKEN))
                    return
                asset = _media_asset_store().get_asset(draft["asset_id"])
                if draft.get("cover_id"):
                    _media_asset_store().cover_bytes(asset.asset_id, draft["cover_id"])
                with tempfile.TemporaryDirectory(prefix="tak-shorts-approved-") as directory:
                    clip = Path(directory) / "approved.mp4"
                    copyfile(asset.path, clip)
                    if digest(clip) != draft["sha256"]:
                        raise ValueError("검토 이후 영상이 변경됐습니다. 다시 검토하세요.")
                    store = _youtube_channel_vault().store
                    if draft.get("mode") == "tiktok_record":
                        video_id = draft["manual_url"].rsplit("/", 1)[-1]
                        store.record_manual_tiktok(manual_tiktok_key(draft["sha256"]), video_id)
                        results = {"tiktok": {"state": "manual", "id": video_id}}
                    else:
                        results = dispatch_review(draft, clip, store, data_dir=DATA_DIR,
                                                  instagram_retry=field("mode") == "retry_instagram")
                self._shorts_distribution_response(receipt(results, ticket=field("ticket"), csrf=_LOCAL_CSRF_TOKEN))
            except DocumentStoreError:
                self._shorts_distribution_selection("클라우드에 연결 또는 게시 기록을 저장하지 못했습니다. 저장소 상태를 확인하세요.", 503)
            except (MediaAssetError, ValueError, buffer_tiktok.BufferError) as error:
                self._shorts_distribution_selection(str(error), 400)
            except (SocialOAuthError, RuntimeError, OSError):
                self._shorts_distribution_selection("전송 환경 또는 결과를 확인할 수 없습니다. 재전송 전 각 계정을 확인하세요.", 503)

        def _handle_scheduled_news_status(self):
            from content_engine.scheduled_news_upload import REVIEW_AUDIENCE, authorize_workflow

            def respond(payload, status=200):
                self._respond(json.dumps(payload, ensure_ascii=False), status, "application/json; charset=utf-8")

            if not authorize_workflow(self.headers.get("Authorization", ""), audience=REVIEW_AUDIENCE):
                respond({"error": "GitHub workflow authorization required."}, 403)
                return
            day = datetime.now(KST).date()
            if parse_qs(urlparse(self.path).query).get("date") != [day.isoformat()]:
                respond({"error": "The review date must match the current date in Korea."}, 400)
                return
            try:
                store = _daily_news_review_store()
                if store is None:
                    raise DocumentStoreError("Daily news review storage is unavailable.")
                review = store.today(day)
            except (DocumentStoreError, OSError):
                respond({"error": "Could not read the daily news review."}, 503)
                return
            if review is None:
                respond({"status": "review_pending", "date": day.isoformat()})
            else:
                respond({"status": "review_ready", **{
                    key: review[key] for key in ("date", "asset_id", "article_count")
                }})

        def _handle_scheduled_news_prepare(self):
            from content_engine.daily_news_review import prepare_scheduled_news
            from content_engine.scheduled_news_upload import REVIEW_AUDIENCE, authorize_workflow

            def respond(payload, status):
                self._respond(json.dumps(payload, ensure_ascii=False), status, "application/json; charset=utf-8")

            self.close_connection = True
            if not authorize_workflow(self.headers.get("Authorization", ""), audience=REVIEW_AUDIENCE):
                respond({"error": "GitHub workflow authorization required."}, 403)
                return
            if self.headers.get("Content-Type") != "application/octet-stream":
                respond({"error": "Expected binary news upload."}, 415)
                return
            try:
                store = _daily_news_review_store()
                if store is None:
                    raise DocumentStoreError("Daily news review storage is unavailable.")
                result = prepare_scheduled_news(self.rfile, _request_body_content_length(self.headers), store)
            except (ValueError, UnicodeError) as error:
                respond({"error": str(error)}, 400)
                return
            except (DocumentStoreError, OSError):
                respond({"error": "Could not save the daily news review."}, 503)
                return
            respond(result, 200)

        def _handle_youtube_shorts(self, approve: bool):
            def respond(payload, status=200):
                self._respond(json.dumps(payload, ensure_ascii=False), status, "application/json; charset=utf-8")

            if not self._require_auth():
                return
            self.close_connection = True
            origin = self.headers.get("Origin", "")
            csrf = self.headers.get("X-TAK-CSRF", "").encode()
            same_origin = _same_origin(
                origin, self.headers.get("Host", ""), self.headers.get("X-Forwarded-Proto", "http"),
                os.getenv("TAK_AUTO_PUBLIC_URL", ""),
            )
            if not hmac.compare_digest(csrf, _LOCAL_CSRF_TOKEN.encode()) or (origin not in {"", "null"} and not same_origin):
                respond({"error": "쇼츠 준비 화면을 다시 열고 검토하세요."}, 403)
                return
            try:
                content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                length = _request_body_content_length(self.headers)
                if approve:
                    if content_type != "application/octet-stream" or not 0 < length <= MAX_VIDEO_BYTES + 50_000:
                        raise ValueError("100MB 이하의 검토한 MP4 영상이 필요합니다.")
                elif content_type != "application/json" or not 0 < length <= 40_000:
                    raise ValueError("영상 검토 정보가 올바르지 않습니다.")
                if not setup_status("youtube_shorts")["ready"]:
                    raise ValueError("먼저 유튜브 채널 연결 설정을 완료하세요.")
                vault = _youtube_channel_vault()
                channel = verified_upload_channel(vault)
                signing_key = _LOCAL_CSRF_TOKEN.encode()
                if not approve:
                    fields = json.loads(_read_utf8_request_body(self.rfile, length))
                    if not isinstance(fields, dict):
                        raise ValueError("영상 검토 정보가 올바르지 않습니다.")
                    ticket = sign_review(fields, channel, signing_key)
                    respond({"ticket": ticket, "description": shorts_description_with_blog(fields["description"])})
                    return

                ticket_line = self.rfile.readline(min(length, 50_000))
                if not ticket_line.endswith(b"\n"):
                    raise ValueError("검토한 영상의 승인 정보가 필요합니다.")
                review = verify_review(ticket_line[:-1].decode("ascii"), channel, signing_key)
                client = YouTubeClient(
                    client_id=os.environ["YOUTUBE_OAUTH_CLIENT_ID"].strip(),
                    client_secret=os.environ["YOUTUBE_OAUTH_CLIENT_SECRET"].strip(),
                    refresh_token=channel["refresh_token"],
                )
                video_id = upload_reviewed_video(self.rfile, length - len(ticket_line), review, client, vault.store)
                respond({"video_id": video_id, "visibility": "private"})
            except (UnicodeError, json.JSONDecodeError, OverflowError):
                respond({"error": "영상 검토 정보가 올바르지 않습니다."}, 400)
            except (YouTubeAPIError, DocumentStoreError, SocialOAuthError, OSError):
                respond({"error": "작업 결과를 확인하지 못했습니다. 업로드를 눌렀다면 YouTube Studio에서 확인하세요."}, 503)
            except ValueError as error:
                respond({"error": str(error)}, 400)

        def _restore_preview_backup(self):
            def respond(payload, status):
                self._respond(json.dumps(payload, ensure_ascii=False), status, "application/json; charset=utf-8")

            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                respond({"error": "JSON 파일만 복구할 수 있습니다."}, 415)
                return
            try:
                length = _request_body_content_length(self.headers)
                if length > _MAX_PREVIEW_BACKUP_BYTES:
                    raise OverflowError
                previews = _validate_draft_restore(_read_utf8_request_body(self.rfile, length))
            except OverflowError:
                respond({"error": "초안 백업이 16MiB 제한을 초과했습니다."}, 413)
                return
            except ValueError as error:
                respond({"error": str(error)}, 400)
                return
            except OSError:
                respond({"error": "초안 복구를 준비하지 못했습니다."}, 503)
                return

            # State-changing requests already hold STATE_MUTATION_LOCK.
            store = _postgres_drafts()
            revision = None
            try:
                if store is None:
                    if (
                        _content_document_key(PREVIEW_PATH) is not None
                        and os.getenv("TAK_AUTO_DATA_BACKEND", "file").strip().lower() == "postgres"
                    ):
                        previous = _read_json(PREVIEW_PATH, [])
                    else:
                        previous = _parse_preview_backup(_read_preview_backup(PREVIEW_PATH))
                else:
                    revision, previous = _load_drafts(store)
            except FileNotFoundError:
                previous = []
            except (ValueError, OSError):
                respond({"error": "현재 초안 파일 상태를 확인할 수 없습니다."}, 409)
                return
            merge_requested = parse_qs(urlparse(self.path).query).get("merge") == ["1"]
            if previous and not merge_requested:
                respond({"error": "저장된 초안이 있어 백업을 덮어쓸 수 없습니다."}, 409)
                return
            try:
                updated, added = _merge_draft_backups(previous, previews) if merge_requested else (previews, len(previews))
                if added:
                    _save_drafts(store, revision, updated)
            except (OSError, ValueError):
                respond({"error": "복구한 초안을 저장하지 못했습니다."}, 507)
                return
            result = {"restored": added}
            if merge_requested:
                result["unchanged"] = len(previews) - added
            respond(result, 201 if added else 200)

        def _do_post_impl(self, *, request_security_checked: bool = False):
            if not request_security_checked and not self._validate_post_security():
                return
            if urlparse(self.path).path == "/previews/restore":
                self._restore_preview_backup()
                return
            if urlparse(self.path).path == "/media/assets/upload":
                self.close_connection = True
                try:
                    length = _request_body_content_length(self.headers)
                except ValueError:
                    self._respond(json.dumps({"error": "요청 본문 구성이 올바르지 않습니다."}), 400, "application/json; charset=utf-8")
                    return
                except OverflowError:
                    self._respond(json.dumps({"error": "Content-Length가 허용 범위를 초과했습니다."}), 413, "application/json; charset=utf-8")
                    return
                if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "video/mp4":
                    self._respond(json.dumps({"error": "video/mp4 형식으로 전송해야 합니다."}), 415, "application/json; charset=utf-8")
                    return
                if length <= 0 or length > 100 * 1024 * 1024:
                    self._respond(json.dumps({"error": "MP4 파일은 1~100MB 범위여야 합니다."}), 413, "application/json; charset=utf-8")
                    return
                try:
                    asset = _media_asset_store().save_stream(
                        self.rfile, length,
                        unquote(self.headers.get("X-Asset-Filename", "video.mp4")),
                    )
                    self._respond(json.dumps(asset.to_public_dict(), ensure_ascii=False), content_type="application/json; charset=utf-8")
                except MediaAssetError as error:
                    self._respond(json.dumps({"error": str(error)}, ensure_ascii=False), 400, "application/json; charset=utf-8")
                except (OSError, DocumentStoreError):
                    self._respond(json.dumps({"error": "영상 파일을 저장하지 못했습니다. 잠시 후 다시 시도하세요."}, ensure_ascii=False), 507, "application/json; charset=utf-8")
                return
            if self.path == "/scout/perplexity":
                report = _read_json(TREND_PATH, {})
                key = os.getenv("TAK_SCOUT_PERPLEXITY_API_KEY", "").strip()
                if not key or not _free_mode():
                    self._respond(_page(report, _load_drafts(_postgres_drafts())[1], "Perplexity 검색을 사용할 수 없습니다."), 503)
                    return
                latest = report.get("perplexity_material_latest") or {}
                batch = latest.get("next_batch", 0)
                try:
                    rows = find_material(key, datetime.now(KST).date(), _safe_http_url, batch=batch,
                                         baseline=_free_article_baseline(report))
                except MaterialSearchError as error:
                    notice = str(error)
                else:
                    if rows:
                        latest["rows"] = rows
                        notice = f"Perplexity 소재 {len(rows)}개를 찾았습니다. 최근 발행일과 기사 근거를 기준으로 정렬했습니다."
                    else:
                        notice = "이번 검색에서 새 소재를 찾지 못했습니다. 이전 후보를 그대로 보여드립니다."
                    latest["next_batch"] = (batch + 1) % 2
                latest["notice"] = notice
                report["perplexity_material_latest"] = latest
                _write_json(TREND_PATH, report)
                self._redirect("/?scout=perplexity#scout-trends")
                return
            if self.path == "/scout/refresh":
                try:
                    report = _refresh_scout_trends(_read_json(TREND_PATH, {}))
                    _write_json(TREND_PATH, report)
                except (OSError, ValueError) as error:
                    self._respond(_page(_read_json(TREND_PATH, {}), _load_drafts(_postgres_drafts())[1], str(error)), 400)
                else:
                    self._redirect("/#scout-trends")
                return
            if self.path == "/scout/import":
                upload = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() == "application/json"
                try:
                    length = _request_body_content_length(self.headers)
                    if length > _MAX_SCOUT_PACK_BYTES or (length and not upload):
                        raise ValueError("2MiB 이하의 탁스카우트 JSON 파일만 불러올 수 있습니다.")
                    if upload:
                        raw = _read_utf8_request_body(self.rfile, length)
                    else:
                        path = Path(os.getenv("TAK_SCOUT_DAILY_PACK", str(ROOT / "data" / "tak_scout_daily.json")))
                        with path.open("rb") as source:
                            data = source.read(_MAX_SCOUT_PACK_BYTES + 1)
                        if len(data) > _MAX_SCOUT_PACK_BYTES:
                            raise ValueError("탁스카우트 일일 후보 파일이 2MiB를 초과했습니다.")
                        raw = data.decode("utf-8")
                    report = _scout_trends(raw, _read_json(TREND_PATH, {}))
                    _write_json(TREND_PATH, report)
                except (OSError, UnicodeError, OverflowError):
                    message = "탁스카우트 파일을 읽거나 저장할 수 없습니다. 일일 후보 JSON을 확인하세요."
                except ValueError as error:
                    message = str(error)
                else:
                    if upload:
                        self._respond('{"ok":true}', content_type="application/json; charset=utf-8")
                    else:
                        self._redirect("/#scout-trends")
                    return
                if upload:
                    self._respond(json.dumps({"error": message}, ensure_ascii=False), 400, "application/json; charset=utf-8")
                else:
                    self._respond(_page(_read_json(TREND_PATH, {}), _load_drafts(_postgres_drafts())[1], message), 400)
                return
            try:
                length = _request_body_content_length(self.headers)
            except ValueError:
                self._respond(_page(_read_json(TREND_PATH, {}), [], "요청 본문 구성이 올바르지 않습니다."), 400)
                return
            except OverflowError:
                self._respond(_page(_read_json(TREND_PATH, {}), [], "요청이 너무 큽니다."), 413)
                return
            if length > (160_000 if self.path == "/perplexity/import" else 16_384):
                self._respond(_page(_read_json(TREND_PATH, {}), [], "요청이 너무 큽니다."), 413)
                return
            try:
                decoded_body = getattr(self, "_prefetched_form_body", None)
                if decoded_body is None:
                    decoded_body = _read_utf8_request_body(self.rfile, length)
            except ValueError as error:
                self._respond(_page(_read_json(TREND_PATH, {}), [], str(error)), 400)
                return
            form = parse_qs(decoded_body)
            if self.path == "/connections/oauth/facebook/select":
                selection_id = form.get("selection_id", [""])[0]
                cookie_id = _cookie_value(self.headers.get("Cookie", ""), "tak_facebook_selection")
                if not selection_id or not cookie_id or not hmac.compare_digest(selection_id, cookie_id):
                    self._respond(_page(_read_json(TREND_PATH, {}), [], "Facebook 페이지 선택 요청이 만료되었습니다. 다시 연결하세요."), 400)
                    return
                pending = _consume_pending_facebook_choices(selection_id)
                if not pending:
                    self._respond(_page(_read_json(TREND_PATH, {}), [], "Facebook 페이지 선택 시간이 만료되었습니다. 다시 연결하세요."), 400)
                    return
                try:
                    created_at = datetime.fromisoformat(str(pending["created_at"]))
                    if datetime.now(timezone.utc) - created_at > timedelta(seconds=FLOW_TTL_SECONDS):
                        raise ValueError("expired")
                    choices = pending.get("choices", [])
                    index = int(form.get("page_index", ["-1"])[0])
                    if not isinstance(choices, list) or index < 0 or index >= len(choices):
                        raise ValueError("invalid page")
                    selected = choices[index]
                    tokens = {"access_token": selected["access_token"], "expires_in": selected.get("expires_in", 0)}
                    profile = {
                        "account_id": selected["account_id"],
                        "account_name": selected["account_name"],
                        "tasks": selected.get("tasks", []),
                    }
                    _oauth_vault().save("facebook", tokens, profile, scopes=str(pending.get("scopes", "")))
                    secure = _oauth_cookie_is_secure("facebook")
                    self._redirect("/?connected=facebook", cookie=_oauth_cookie("tak_facebook_selection", "", secure=secure, clear=True))
                except (KeyError, TypeError, ValueError, SocialOAuthError) as error:
                    safe_message = str(error) if isinstance(error, SocialOAuthError) else "Facebook 페이지 선택을 완료하지 못했습니다. 다시 연결하세요."
                    self._respond(_page(_read_json(TREND_PATH, {}), [], safe_message), 400)
                return
            report = _read_json(TREND_PATH, {})
            draft_store = _postgres_drafts()
            draft_revision, previews = _load_drafts(draft_store)
            queue = open_publishing_queue(QUEUE_PATH)
            try:
                if self.path == "/news-brief/review":
                    entry = _brief_review_entry(report, form)
                    brief = report.get("daily_brief") or {}
                    entries = [row for row in _brief_reviewed_entries(report) if row.get("candidate_id") != entry["candidate_id"]]
                    if any(row.get("source_url") == entry["source_url"] for row in entries):
                        raise ValueError("이 원문 주소는 이미 다른 요약에서 사용 중입니다.")
                    entries.append(entry)
                    if len(entries) > 10:
                        raise ValueError("검토한 뉴스 요약은 최대 10개입니다.")
                    report["daily_brief"] = {**brief, "entries": entries}
                    report["daily_brief"].pop("finalized", None)
                    _write_json(TREND_PATH, report)
                    self._redirect("/#daily-news")
                    return
                if self.path == "/news-brief/remove":
                    candidate_id = form.get("candidate_id", [""])[0]
                    entries = _brief_reviewed_entries(report)
                    remaining = [row for row in entries if row.get("candidate_id") != candidate_id]
                    if len(remaining) == len(entries):
                        raise ValueError("삭제할 요약을 찾지 못했습니다.")
                    report["daily_brief"] = {"entries": remaining}
                    _write_json(TREND_PATH, report)
                    self._redirect("/#daily-news")
                    return
                if self.path == "/news-brief/finalize":
                    finalized = _finalize_brief(report)
                    report["daily_brief"] = {**(report.get("daily_brief") or {}), "finalized": finalized}
                    _write_json(TREND_PATH, report)
                    self._redirect("/#daily-news")
                    return
                if self.path == "/connections/disconnect":
                    platform = form.get("platform", [""])[0]
                    vault = _youtube_channel_vault() if platform == "youtube_shorts" else _oauth_vault()
                    vault.disconnect(platform)
                    self._redirect("/youtube-shorts" if platform == "youtube_shorts" else "/?disconnected=" + platform)
                    return
                if self.path == "/manual":
                    item = _manual_trend(form)
                    report = {
                        **report,
                        "researched_at": utc_now(), "model": "manual-input",
                        "citations": item["source_urls"],
                        "trends": [item] + (report.get("trends") or [])[:19],
                        "daily_brief": report.get("daily_brief") or {},
                    }
                    _write_json(TREND_PATH, report)
                    self._respond(_page(report, previews, queue_snapshot=queue.snapshot()))
                    return
                if self.path == "/perplexity/import":
                    title = form.get("title", [""])[0].strip()
                    candidate_title = form.get("candidate_title", [""])[0].strip()
                    source_input = form.get("source_url", [""])[0].strip()
                    combined_body = form.get("combined_body", [""])[0].strip()
                    blog_body = form.get("blog_body", [""])[0].strip()
                    shorts_body = form.get("shorts_body", [""])[0].strip()
                    include_shorts = form.get("include_shorts", [""])[0] == "yes"
                    if combined_body:
                        if blog_body or shorts_body:
                            raise ValueError("전체 답변과 개별 원고 중 한 방식만 입력하세요.")
                        blog_body, shorts_body = _split_pasted_draft(combined_body, include_shorts=include_shorts)
                    title, blog_body = _clean_blog(blog_body, title)
                    if blog_body == "부적합 소재":
                        raise ValueError("부적합 소재입니다. 경매·부동산·대출 관련 소재를 선택하세요.")
                    title = title or _plain_blog_text(candidate_title)
                    source = _safe_http_url(source_input) if source_input else _official_source_url_from_answer(combined_body or blog_body)
                    if not title or len(title) > 200:
                        raise ValueError("답변에서 원고 제목을 읽지 못했습니다. Perplexity 답변에 제목을 포함하거나 1단계에서 소재를 선택하세요.")
                    if (
                        not source or not source.startswith("https://")
                        or (urlparse(source).hostname or "").lower().rstrip(".") in {"news.google.com", "news.ycombinator.com"}
                    ):
                        if not _free_mode():
                            raise ValueError("답변에서 원문 주소를 읽지 못했습니다. Perplexity에 '확인한 공식 원문 URL'을 포함해 달라고 한 뒤 답변 전체를 붙여넣으세요.")
                        source = None
                    blog_body = _without_pasted_source(blog_body)
                    blog_url_input = form.get("blog_url", [""])[0].strip()
                    if not blog_url_input:
                        blog_url_input = _saved_blog_url(previews)
                    blog_url = _safe_http_url(blog_url_input) if blog_url_input else ""
                    if blog_url_input and (not blog_url or not blog_url.startswith("https://")):
                        raise ValueError("내 블로그 주소는 HTTPS 링크로 입력하세요.")
                    if form.get("copy_preview") == ["yes"]:
                        body = _append_blog_footer(blog_body, "", title) if blog_body else ""
                        self._respond(json.dumps({"title": title, "body": body}, ensure_ascii=False),
                                      content_type="application/json; charset=utf-8")
                        return
                    if not 300 <= len(blog_body) <= 8000:
                        raise ValueError("블로그 원고는 300~8000자로 입력하세요.")
                    if shorts_body and not 50 <= len(shorts_body) <= 8000:
                        raise ValueError("쇼츠 대본은 50~8000자로 입력하세요.")
                    if include_shorts and not shorts_body:
                        raise ValueError("쇼츠도 만들기로 선택했습니다. 답변에 쇼츠 대본을 넣으세요.")
                    blog_body = _append_blog_footer(blog_body, blog_url, title)
                    source_urls = [source] if source else []
                    identity_parts = title + "\n" + source if source else json.dumps([title, blog_body, shorts_body], ensure_ascii=False)
                    identity = hashlib.sha256(identity_parts.encode("utf-8")).hexdigest()[:16]
                    preview = {
                        "keyword": title, "knowledge_id": "trend-preview-" + identity,
                        "created_at": utc_now(), "status": "preview_only_not_approved",
                        "content_model": "perplexity-free-paste",
                        "author_blog_url": blog_url,
                        "warning": "Perplexity 무료 웹 검색에서 붙여넣은 미승인 초안입니다. 원문 사실과 최신성을 사람이 확인한 뒤 수동 게시하세요.",
                        "blog": {"title": title, "body": blog_body},
                        "shorts": ([{"title": title, "body": shorts_body}] if shorts_body else []),
                        "threads": [], "facebook": {}, "source_urls": source_urls,
                        "source_integrity": _evaluate_source_integrity({"source_urls": source_urls}, {}),
                    }
                    preview["claim_coverage"] = _evaluate_claim_citation_coverage(preview, source_urls)
                    matching_draft = next((row for row in previews if _same_preview_topic(row, preview)), None)
                    if matching_draft and _has_reviewed_draft(matching_draft):
                        raise ValueError("이 기사에는 직접 수정한 원고가 있습니다. 기존 초안을 열어 수정하거나 복구하세요. 새 답변으로 덮어쓰지 않았습니다.")
                    previews = [row for row in previews if not _same_preview_topic(row, preview)]
                    previews.insert(0, preview)
                    _save_drafts(draft_store, draft_revision, previews)
                    self._redirect("/#draft-" + _draft_fingerprint(preview))
                    return
                if self.path == "/discover":
                    provider = _paid_research_provider()
                    discovered = discover_trends(provider)
                    report = {**report, **discovered.to_dict()}
                    _write_json(TREND_PATH, report)
                    self._respond(_page(report, previews, queue_snapshot=queue.snapshot()))
                    return
                if self.path == "/generate":
                    if not report.get("trends"):
                        raise ValueError("먼저 최신 트렌드를 조사하세요.")
                    index = int(form.get("index", ["-1"])[0])
                    if index < 0 or index >= len(report["trends"]):
                        raise ValueError("선택한 트렌드가 없습니다.")
                    selected_insights = _select_accepted_strategy_insights(
                        form.get("insight_id", []),
                    )
                    item = report["trends"][index]
                    if _scout_age_warning(item) and form.get("confirm_source_age", [""])[0] != "yes":
                        raise ValueError("발행 시각을 확인한 뒤 확인란을 선택하세요.")
                    provider = None if _free_mode() or item.get("origin") == "tak-scout" else _paid_research_provider()
                    preview = _make_preview(
                        item, report, provider=provider,
                        strategy_insights=selected_insights,
                    )
                    matching_draft = next((row for row in previews if _same_preview_topic(row, preview)), None)
                    if matching_draft and _has_reviewed_draft(matching_draft):
                        raise ValueError("이 기사에는 직접 수정한 원고가 있습니다. 기존 초안을 열어 수정하거나 복구하세요. 새 답변으로 덮어쓰지 않았습니다.")
                    previews = [row for row in previews if not _same_preview_topic(row, preview)]
                    previews.insert(0, preview)
                    _save_drafts(draft_store, draft_revision, previews)
                    self._respond(_page(report, previews, queue_snapshot=queue.snapshot()))
                    return
                if self.path == "/scout/edit":
                    index = int(form.get("preview_index", ["-1"])[0])
                    if index < 0 or index >= len(previews):
                        raise ValueError("수정할 초안을 찾을 수 없습니다.")
                    preview = previews[index]
                    target = form.get("target", [""])[0]
                    if preview.get("content_model") not in {"tak-scout-template", "perplexity-free-paste"} or target not in {"blog.body", "shorts.0.body"}:
                        raise ValueError("수정할 원고를 찾을 수 없습니다.")
                    current = _read_editorial_target(preview, target)
                    supplied_hash = form.get("base_hash", [""])[0]
                    expected_hash = hashlib.sha256(current.encode("utf-8")).hexdigest()
                    if not supplied_hash.isascii() or not hmac.compare_digest(supplied_hash, expected_hash):
                        raise ValueError("원고가 바뀌었습니다. 새로고침 후 다시 수정하세요.")
                    revised = form.get("body", [""])[0].strip()
                    if target == "blog.body":
                        _, revised = _clean_blog(revised, str(preview.get("blog", {}).get("title") or ""))
                        revised = _without_pasted_source(revised)
                    if not revised or len(revised) > 8000:
                        raise ValueError("수정 원고는 1~8000자여야 합니다.")
                    if revised == current:
                        raise ValueError("수정한 내용이 원문과 같습니다.")
                    revision_id = secrets.token_urlsafe(18)
                    history = preview.setdefault("editorial_history", [])
                    history.insert(0, {
                        "target": target, "before": current, "after": revised,
                        "revision_id": revision_id, "applied_at": utc_now(),
                        "applied_by": os.getenv("TAK_WEB_USERNAME", "local-user").strip() or "local-user",
                    })
                    preview["editorial_history"] = history[:20]
                    _write_editorial_target(preview, target, revised)
                    _refresh_preview_editorial_checks(preview)
                    _save_drafts(draft_store, draft_revision, previews)
                    if _free_mode():
                        self._redirect("/#draft-" + _draft_fingerprint(preview))
                    else:
                        self._respond(_page(report, previews, "수정한 원고를 저장했습니다.", queue.snapshot()))
                    return
                if self.path == "/editorial/revise":
                    preview_index = int(form.get("preview_index", ["-1"])[0])
                    recommendation_index = int(form.get("recommendation_index", ["-1"])[0])
                    if preview_index < 0 or preview_index >= len(previews):
                        raise ValueError("수정할 콘텐츠 미리보기를 찾을 수 없습니다.")
                    preview = previews[preview_index]
                    recommendations = preview.get("editorial_recommendations") or []
                    if recommendation_index < 0 or recommendation_index >= len(recommendations):
                        raise ValueError("수정 제안을 찾을 수 없습니다.")
                    recommendation = recommendations[recommendation_index]
                    supplied_key = form.get("recommendation_key", [""])[0]
                    if not supplied_key or not hmac.compare_digest(
                        supplied_key, _editorial_recommendation_key(recommendation, str(preview.get("knowledge_id") or "")),
                    ):
                        raise ValueError("수정 제안 목록이 갱신되었습니다. 최신 화면에서 다시 선택하세요.")
                    target_info = _editorial_target(recommendation)
                    if target_info is None:
                        raise ValueError("이 항목은 자동 수정 문구 생성 대상이 아닙니다. 전용 편집기에서 직접 수정하세요.")
                    target, _section = target_info
                    original_text = _read_editorial_target(preview, target)
                    if not original_text:
                        raise ValueError("수정 대상 원문이 비어 있어 진행할 수 없습니다.")
                    provider = _paid_research_provider()
                    result = provider.search(
                        _build_editorial_revision_prompt(preview, recommendation, target, original_text),
                        system_prompt=(
                            "당신은 보수적인 편집자입니다. 제공된 원문과 참고 URL 범위 밖의 사실을 만들지 않습니다. "
                            "요청된 JSON 구조를 엄격히 지키며, 검증되지 않은 주장은 반드시 미확인 목록에 남깁니다."
                        ),
                    )
                    parsed_revision = _parse_editorial_revision(result.answer)
                    if parsed_revision["revised_text"] == original_text.strip():
                        raise ValueError("수정 결과가 원문과 같습니다. 다른 수정 방향으로 다시 요청하세요.")
                    revision = {
                        "revision_id": secrets.token_urlsafe(18),
                        "recommendation_index": recommendation_index,
                        "area": str(recommendation.get("area") or ""),
                        "target": target,
                        "base_text": original_text,
                        "revised_text": parsed_revision["revised_text"],
                        "changes": parsed_revision["changes"],
                        "unresolved_claims": parsed_revision["unresolved_claims"],
                        "created_at": utc_now(),
                        "status": "pending_review",
                        "model": result.model,
                        "citations": list(result.citations)[:20],
                    }
                    revisions = preview.setdefault("editorial_revisions", [])
                    revisions.insert(0, revision)
                    preview["editorial_revisions"] = revisions[:20]
                    _save_drafts(draft_store, draft_revision, previews)
                    self._respond(_page(report, previews, "수정 문구를 생성했습니다. 원문과 비교한 뒤 직접 적용 여부를 결정하세요.", queue.snapshot()))
                    return
                if self.path == "/editorial/apply":
                    preview_index = int(form.get("preview_index", ["-1"])[0])
                    revision_id = form.get("revision_id", [""])[0]
                    if preview_index < 0 or preview_index >= len(previews) or not revision_id:
                        raise ValueError("적용할 수정본을 찾을 수 없습니다.")
                    preview = previews[preview_index]
                    applied_by = os.getenv("TAK_WEB_USERNAME", "local-user").strip() or "local-user"
                    confirm_unresolved = form.get("confirm_unresolved", [""])[0] == "1"
                    _apply_editorial_revision(preview, revision_id, applied_by, confirm_unresolved=confirm_unresolved)
                    _save_drafts(draft_store, draft_revision, previews)
                    self._respond(_page(report, previews, "선택한 수정본을 적용했습니다. 원문은 수정 이력에 보존했습니다.", queue.snapshot()))
                    return
                if self.path == "/editorial/revert":
                    preview_index = int(form.get("preview_index", ["-1"])[0])
                    revision_id = form.get("revision_id", [""])[0]
                    if preview_index < 0 or preview_index >= len(previews) or not revision_id:
                        raise ValueError("복구할 수정 이력을 찾을 수 없습니다.")
                    preview = previews[preview_index]
                    _revert_editorial_revision(preview, revision_id)
                    _save_drafts(draft_store, draft_revision, previews)
                    self._respond(_page(report, previews, "선택한 수정 적용을 되돌렸습니다. 복구 이력은 보존했습니다.", queue.snapshot()))
                    return
                if self.path == "/queue/approve":
                    index = int(form.get("preview_index", ["-1"])[0])
                    if index < 0 or index >= len(previews):
                        raise ValueError("승인할 콘텐츠 초안을 찾을 수 없습니다.")
                    preview = previews[index]
                    fingerprint = _draft_fingerprint(preview)
                    supplied = form.get("draft_fingerprint", [""])[0]
                    if not supplied.isascii() or not hmac.compare_digest(supplied, fingerprint):
                        raise ValueError("초안이 갱신되었습니다. 최신 화면에서 내용을 검토한 뒤 승인하세요.")
                    platform = form.get("platform", [""])[0]
                    if platform == "tiktok":
                        raise ValueError("지원하지 않는 게시 플랫폼입니다.")
                    if platform == "youtube_shorts":
                        raise ValueError("유튜브 쇼츠 준비 화면에서 영상을 확인한 뒤 승인하세요.")
                    local_time = datetime.strptime(form.get("scheduled_at", [""])[0], "%Y-%m-%dT%H:%M")
                    scheduled_at = local_time.replace(tzinfo=KST)
                    content_id = "trend-" + fingerprint[:20]
                    media_asset_id = form.get("media_asset_id", [""])[0]
                    payloads = _queue_payload_for_platform(preview, platform, media_asset_id)
                    knowledge_id = str(preview.get("knowledge_id") or "")
                    source_url = str((preview.get("source_urls") or [""])[0] or "")
                    for payload in payloads:
                        payload["_knowledge_id"] = knowledge_id
                        payload["_source_url"] = source_url
                    approver = os.getenv("TAK_WEB_USERNAME", "local-user").strip() or "local-user"
                    enqueued = [queue.enqueue_approved(
                        content_id=f"{content_id}-{platform}-{payload_index + 1}",
                        platform=platform, payload=payload,
                        scheduled_at=scheduled_at, approved_by=approver,
                    ) for payload_index, payload in enumerate(payloads)]
                    self._respond(_page(report, previews, f"{len(enqueued)}개 작업을 승인하고 예약했습니다.", queue.snapshot()))
                    return
                if self.path == "/connections/verify":
                    platform = form.get("platform", [""])[0]
                    checks = _read_connection_checks()
                    checks, message = _run_connection_verification(platform, checks)
                    _write_json(CONNECTION_CHECKS_PATH, checks)
                    self._respond(_page(report, previews, message, queue.snapshot(), checks))
                    return
                if self.path == "/queue/confirm-published":
                    current = datetime.now(timezone.utc)
                    queue.confirm_published(
                        form.get("item_id", [""])[0],
                        remote_id=form.get("remote_id", [""])[0],
                        reviewed_by=os.getenv("TAK_WEB_USERNAME", "local-user").strip() or "local-user",
                        now=current,
                    )
                    self._respond(_page(report, previews, "플랫폼 게시 이력을 확인 완료로 기록했습니다.", queue.snapshot()))
                    return
                if self.path == "/queue/retry":
                    current = datetime.now(timezone.utc)
                    queue.retry_after_review(
                        form.get("item_id", [""])[0],
                        scheduled_at=current + timedelta(seconds=45),
                        reviewed_by=os.getenv("TAK_WEB_USERNAME", "local-user").strip() or "local-user",
                        now=current,
                    )
                    self._respond(_page(report, previews, "미게시 확인을 기록하고 제한된 재시도를 예약했습니다.", queue.snapshot()))
                    return
                if self.path == "/queue/close-unpublished":
                    if form.get("confirmed_unpublished", [""])[0] != "yes":
                        raise QueueError("플랫폼에 게시되지 않았음을 먼저 확인하세요.")
                    queue.close_unpublished(
                        form.get("item_id", [""])[0],
                        reviewed_by=os.getenv("TAK_WEB_USERNAME", "local-user").strip() or "local-user",
                    )
                    self._respond(_page(report, previews, "미게시 확인을 기록하고 재시도 없이 종료했습니다.", queue.snapshot()))
                    return
                self._respond(_page(report, previews, "지원하지 않는 요청입니다."), 404)
            except QueueStoreError:
                raise
            except Exception as error:
                # Never print request credentials or full exception payloads into the page.
                message = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__
                if self.path == "/perplexity/import" and form.get("copy_preview") == ["yes"]:
                    self._respond(json.dumps({"error": message}, ensure_ascii=False), 400,
                                  "application/json; charset=utf-8")
                    return
                retained = form if self.path == "/perplexity/import" and isinstance(error, ValueError) else None
                self._respond(_page(report, previews, message, queue.snapshot(), import_values=retained), 400)

        def log_message(self, _format, *_args):
            return

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.getenv("TAK_AUTO_HOST", "127.0.0.1"), help="바인딩 주소 (클라우드: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8765")))
    parser.add_argument("--check-draft-backup", type=Path, help="서버 실행 없이 복구용 JSON 백업을 검사합니다.")
    args = parser.parse_args(argv)
    if args.check_draft_backup is not None:
        try:
            original = _read_preview_backup(args.check_draft_backup, validate_json=False)
            previews = _validate_draft_restore(original)
        except OSError:
            parser.exit(1, "초안 백업 파일을 읽거나 검사할 수 없습니다.\n")
        except ValueError as error:
            parser.exit(1, f"{error}\n")
        print(json.dumps({"draft_count": len(previews), "sha256": hashlib.sha256(original.encode("utf-8")).hexdigest()}))
        return 0
    username = os.getenv("TAK_WEB_USERNAME", "").strip()
    password = os.getenv("TAK_WEB_PASSWORD", "")
    auth_configured = bool(username and password.strip())
    auth_partial = bool(username) != bool(password.strip())
    is_loopback = args.host in {"127.0.0.1", "localhost"}
    if not is_loopback and not auth_configured:
        parser.error("외부 공개 서버는 TAK_WEB_USERNAME과 TAK_WEB_PASSWORD 인증 설정이 필수입니다.")
    if is_loopback and auth_partial:
        parser.error("웹 인증을 사용하려면 TAK_WEB_USERNAME과 TAK_WEB_PASSWORD를 모두 설정하세요. 미설정 시 로컬 개발 모드로 실행됩니다.")
    if not 1 <= args.port <= 65535:
        parser.error("--port는 1~65535 범위여야 합니다.")
    print("TAK AUTO Trend Content Factory")
    print(f"바인딩: {args.host}:{args.port}")
    print(f"데이터 디렉터리: {DATA_DIR}")
    if USING_EPHEMERAL_STORAGE:
        print("주의: 설정된 저장 경로를 쓸 수 없어 임시 저장소(/tmp)를 사용합니다. 재시작·재배포 시 데이터가 사라질 수 있습니다.")
    print("웹 인증: 설정됨" if auth_configured else "웹 인증: 로컬 개발 모드")
    print("Perplexity API 키: 설정됨" if os.getenv("TAK_SCOUT_PERPLEXITY_API_KEY") else "Perplexity API 키: 미설정")
    print("종료: Ctrl+C")
    server = ThreadingHTTPServer((args.host, args.port), create_handler())
    scheduler_thread, scheduler_stop = start_scheduler(QUEUE_PATH)
    if os.getenv("TAK_AUTO_DATA_BACKEND", "").lower() == "postgres":
        from content_engine import instagram_reels_worker
        instagram_reels_worker.start_worker(scheduler_stop, lambda: _youtube_channel_vault().store)
        longform_publish.start_worker(scheduler_stop)
        longform_international_publish.start_worker(scheduler_stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n종료합니다.")
    finally:
        scheduler_stop.set()
        scheduler_thread.join(timeout=2)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
