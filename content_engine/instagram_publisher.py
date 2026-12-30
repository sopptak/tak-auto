"""Instagram Reels publishing through the Instagram Login Graph API.

The media must be reachable at a public HTTPS URL: Meta fetches it from its
servers. This adapter deliberately does not accept local filesystem paths.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from urllib.request import Request, urlopen


class InstagramConfigurationError(ValueError):
    """Missing or invalid Instagram publishing configuration."""


class InstagramAPIError(RuntimeError):
    """Instagram Graph API or transport failure."""

    def __init__(self, message, *, stage="", code=""):
        super().__init__(message)
        self.stage = stage
        self.code = code


def _graph_error(payload, fallback):
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict) and type(error.get("code")) is int:
        code = str(error["code"])
        if type(error.get("error_subcode")) is int:
            code += "/" + str(error["error_subcode"])
        return code
    return fallback


@dataclass(frozen=True)
class InstagramPublishResult:
    media_id: str


def _request_json(method: str, url: str, *, access_token: str,
                  fields: Mapping[str, object] | None = None,
                  timeout_seconds: float = 30.0) -> Mapping[str, object]:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "graph.instagram.com":
        raise InstagramAPIError("허용되지 않은 Instagram API 주소입니다.")
    headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token}",
               "User-Agent": "TAK-AUTO/1.0"}
    body = None
    if fields is not None:
        encoded = urlencode({key: str(value) for key, value in fields.items()})
        if method.upper() == "GET":
            query = list(parse_qsl(parsed.query, keep_blank_values=True))
            query.extend((key, str(value)) for key, value in fields.items())
            url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))
        else:
            body = encoded.encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            raw = response.read(1_000_001)
    except HTTPError as error:
        code = f"HTTP {error.code}"
        try:
            code = _graph_error(json.loads(error.read(65536)), code)
        except (ValueError, OSError):
            pass
        raise InstagramAPIError("Instagram API 요청 실패", code=code) from None
    except (URLError, TimeoutError, OSError):
        raise InstagramAPIError("Instagram API 통신 결과를 확인할 수 없습니다.", code="network") from None
    if len(raw) > 1_000_000:
        raise InstagramAPIError("Instagram API 응답이 너무 큽니다.")
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise InstagramAPIError("Instagram API 응답을 해석하지 못했습니다.") from None
    if not isinstance(result, dict):
        raise InstagramAPIError("Instagram API 응답 형식이 올바르지 않습니다.")
    if result.get("error"):
        raise InstagramAPIError("Instagram이 요청을 거부했습니다.", code=_graph_error(result, "rejected"))
    return result


InstagramTransport = Callable[..., Mapping[str, object]]


@dataclass(frozen=True)
class InstagramClient:
    access_token: str
    instagram_user_id: str
    api_version: str = "v27.0"
    timeout_seconds: float = 30.0
    transport: InstagramTransport = _request_json
    sleep: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        if not self.access_token.strip():
            raise InstagramConfigurationError("Instagram 액세스 토큰이 없습니다.")
        if not self.instagram_user_id.strip() or not self.instagram_user_id.isdigit():
            raise InstagramConfigurationError("Instagram 프로페셔널 계정 ID가 올바르지 않습니다.")
        if not self.api_version.startswith("v") or not self.api_version[1:].replace(".", "").isdigit():
            raise InstagramConfigurationError("META_GRAPH_API_VERSION 설정을 확인하세요.")

    @property
    def _base(self) -> str:
        return f"https://graph.instagram.com/{self.api_version}"

    @classmethod
    def from_environment_or_oauth(
        cls, environ: Mapping[str, str] | None = None
    ) -> "InstagramClient":
        """Build a read client from the encrypted Instagram Login connection."""
        values = os.environ if environ is None else environ
        encryption_key = str(values.get("TAK_AUTO_OAUTH_ENCRYPTION_KEY", "")).strip()
        if not encryption_key:
            raise InstagramConfigurationError("TAK_AUTO_OAUTH_ENCRYPTION_KEY 환경변수가 필요합니다.")
        from .social_oauth import OAuthTokenVault, SocialOAuthError, TOKEN_FILE_NAME
        from .social_oauth_storage import open_social_token_vault

        data_dir = Path(
            values.get("TAK_AUTO_DATA_DIR", str(Path(__file__).resolve().parents[1] / "data"))
        )
        try:
            vault = open_social_token_vault(data_dir / TOKEN_FILE_NAME, encryption_key,
                                            environ=values, disk_vault=OAuthTokenVault)
            connection = vault.get("instagram_reels")
        except SocialOAuthError as error:
            raise InstagramConfigurationError(str(error)) from None
        if not connection:
            raise InstagramConfigurationError("Instagram Reels 웹 OAuth 계정 연결이 필요합니다.")
        scopes = {
            scope for scope in re.split(r"[,\s]+", str(connection.get("granted_scopes", ""))) if scope
        }
        if "instagram_business_basic" not in scopes:
            raise InstagramConfigurationError(
                "Instagram 게시물 읽기 권한( instagram_business_basic )이 승인되어야 합니다."
            )
        expires_at = str(connection.get("expires_at") or "").strip()
        if expires_at:
            try:
                expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            except ValueError:
                raise InstagramConfigurationError("Instagram OAuth 만료 시각을 확인할 수 없습니다.") from None
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires <= datetime.now(timezone.utc):
                raise InstagramConfigurationError(
                    "Instagram OAuth 토큰이 만료되었습니다. 계정을 다시 연결하세요."
                )
        return cls(
            access_token=str(connection.get("access_token") or ""),
            instagram_user_id=str(connection.get("account_id") or ""),
            api_version=str(values.get("META_GRAPH_API_VERSION", "v27.0")),
        )

    def get_media_performance(self, media_id: str) -> Mapping[str, object]:
        """Read Instagram's documented likes/comments fields for one owned media item."""
        identifier = str(media_id).strip()
        if not identifier.isdigit():
            raise ValueError("Instagram 미디어 ID는 숫자여야 합니다.")
        result = self.transport(
            "GET", f"{self._base}/{identifier}", access_token=self.access_token,
            fields={"fields": "id,media_type,like_count,comments_count"},
            timeout_seconds=self.timeout_seconds,
        )
        returned_id = str(result.get("id") or "")
        if returned_id != identifier:
            raise InstagramAPIError("Instagram API 응답의 미디어 ID가 요청과 일치하지 않습니다.")
        return result

    def _reel_request(self, stage, method, url, *, fields):
        try:
            return self.transport(method, url, access_token=self.access_token,
                                  fields=fields, timeout_seconds=self.timeout_seconds)
        except InstagramAPIError as error:
            raise InstagramAPIError("Instagram 요청 실패", stage=stage, code=error.code or "response") from None

    def _reel_status_response(self, container_id: str):
        return self._reel_request("영상 처리", "GET", f"{self._base}/{container_id}",
                                  fields={"fields": "status_code,status"})

    def reel_status(self, container_id: str) -> str:
        if not re.fullmatch(r"[0-9]+", container_id):
            raise ValueError("Instagram 릴스 접수 ID가 올바르지 않습니다.")
        return str(self._reel_status_response(container_id).get("status_code") or "").upper()

    def publish_reel(self, *, video_url: str, caption: str, share_to_feed: bool = True, cover_url: str = "",
                     poll_attempts: int = 6, poll_interval_seconds: float = 60.0,
                     container_id: str = "", on_container: Callable[[str], None] | None = None,
                     defer: bool = False) -> InstagramPublishResult | None:
        parsed = urlsplit(video_url.strip())
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Instagram 릴스 영상은 공개 HTTPS URL이어야 합니다.")
        if len(caption) > 2200:
            raise ValueError("Instagram 릴스 캡션은 2,200자 이하여야 합니다.")
        if poll_attempts < 1 or poll_attempts > 12:
            raise ValueError("영상 처리 확인 횟수는 1~12회여야 합니다.")
        if defer and not on_container:
            raise ValueError("Instagram 접수 기록을 저장할 수 없습니다.")

        # Step 1: ask Meta to fetch the publicly hosted video into a media container.
        fields = {"media_type": "REELS", "video_url": video_url.strip(),
                  "caption": caption, "share_to_feed": str(bool(share_to_feed)).lower()}
        if cover_url:
            cover = urlsplit(cover_url)
            if cover.scheme != "https" or not cover.hostname or cover.username or cover.password:
                raise ValueError("Instagram 썸네일은 공개 HTTPS URL이어야 합니다.")
            fields["cover_url"] = cover_url
        if container_id:
            if not re.fullmatch(r"[0-9]+", container_id):
                raise ValueError("Instagram 릴스 접수 ID가 올바르지 않습니다.")
        else:
            container = self._reel_request(
                "릴스 접수", "POST", f"{self._base}/{self.instagram_user_id}/media", fields=fields,
            )
            container_id = str(container.get("id") or "").strip()
            if not container_id:
                raise InstagramAPIError("Instagram 릴스 컨테이너 ID가 응답에 없습니다.", stage="릴스 접수", code="missing_id")
        if on_container:
            on_container(container_id)
        if defer:
            return None

        # Step 2: wait for Meta to finish fetching/transcoding the video.
        status: Mapping[str, object] = {}
        for attempt in range(poll_attempts):
            status = self._reel_status_response(container_id)
            code = str(status.get("status_code") or "").upper()
            if code == "FINISHED":
                break
            if code in {"ERROR", "EXPIRED"}:
                subcode = re.search(r"\b\d{5,10}\b", str(status.get("status") or ""))
                raise InstagramAPIError("Instagram 영상 처리 실패", stage="영상 처리",
                                        code=f"{code}/{subcode[0]}" if subcode else code)
            if code != "IN_PROGRESS":
                raise InstagramAPIError("Instagram 영상 처리 상태를 확인할 수 없습니다.", stage="영상 처리",
                                        code="PUBLISHED" if code == "PUBLISHED" else "unknown_status")
            if attempt < poll_attempts - 1:
                self.sleep(poll_interval_seconds)
        else:
            raise InstagramAPIError("Instagram 영상 처리가 아직 끝나지 않았습니다. 게시하지 않았습니다.",
                                    stage="영상 처리", code="timeout")

        return self.publish_finished_reel(container_id)

    def publish_finished_reel(self, container_id: str) -> InstagramPublishResult:
        """Only call after FINISHED and, for web reviews, a durable final-publish claim."""
        published = self._reel_request(
            "최종 게시", "POST", f"{self._base}/{self.instagram_user_id}/media_publish",
            fields={"creation_id": container_id},
        )
        media_id = str(published.get("id") or "").strip()
        if not media_id:
            raise InstagramAPIError("Instagram 게시 응답에 미디어 ID가 없습니다.", stage="최종 게시", code="missing_id")
        return InstagramPublishResult(media_id=media_id)
