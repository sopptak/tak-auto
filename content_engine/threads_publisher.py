"""Threads 공식 Graph API를 통한 콘텐츠 게시 클라이언트."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


class ThreadsConfigurationError(ValueError):
    """Threads API 호출에 필요한 환경 설정이 없을 때 발생한다."""


class ThreadsAPIError(ValueError):
    """Threads Graph API 호출이 실패하거나 비정상 응답을 반환할 때 발생한다."""

    def __init__(self, message, *, stage="", code=""):
        super().__init__(message)
        self.stage = stage
        self.code = code


# 6-01: 공식 문서(https://developers.facebook.com/documentation/threads/insights)의
# media insights 엔드포인트가 지원하는 metric 전체(웹 검색으로 확인, 임의 추정 아님).
DEFAULT_INSIGHTS_METRICS: tuple[str, ...] = ("views", "likes", "replies", "reposts", "quotes", "shares")


@dataclass(frozen=True)
class ThreadsPublishResult:
    """Threads 게시 성공 결과."""

    id: str


@dataclass(frozen=True)
class ThreadsProfile:
    """Threads 계정 프로필 정보."""

    id: str
    username: str
    name: str | None = None


ThreadsTransport = Callable[[str, str, Mapping[str, str], Mapping[str, object] | None, float], Mapping[str, object]]


def _default_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, object] | None,
    timeout_seconds: float,
) -> Mapping[str, object]:
    data_bytes = None
    if payload is not None and method.upper() == "POST":
        data_bytes = urlencode({k: str(v) for k, v in payload.items() if v is not None}).encode("utf-8")

    request = Request(
        url,
        data=data_bytes,
        headers=dict(headers),
        method=method.upper(),
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise ThreadsAPIError(_safe_http_error_message(error), code=f"HTTP {error.code}") from None
    except Exception as error:
        raise ThreadsAPIError(f"Threads API 통신 실패: {type(error).__name__}") from None

    if not isinstance(data, dict):
        raise ThreadsAPIError("Threads API 응답은 JSON 객체여야 합니다.")
    return data


def _safe_http_error_message(error: HTTPError) -> str:
    """HTTP 에러 응답에서 민감정보(토큰 등)를 제외하고 안전한 오류 필드만 추출한다."""
    details = []
    try:
        body = json.loads(error.read().decode("utf-8"))
        error_obj = body.get("error", {}) if isinstance(body, dict) else {}
        if isinstance(error_obj, dict):
            for field in ("message", "type", "code", "error_subcode", "fbtrace_id"):
                val = error_obj.get(field)
                if val is not None and str(val):
                    details.append(f"{field}={val}")
    except (UnicodeDecodeError, json.JSONDecodeError, OSError):
        pass
    detail_text = "; ".join(details) if details else "Threads API 오류 상세를 읽을 수 없습니다."
    return f"Threads HTTP {error.code}: {detail_text}"


@dataclass(frozen=True)
class ThreadsClient:
    """Threads Graph API 클라이언트."""

    access_token: str
    api_base: str = "https://graph.threads.net"
    timeout_seconds: float = 30.0
    transport: ThreadsTransport = _default_http_transport

    @classmethod
    def from_environment(
        cls,
        environ: Mapping[str, str] | None = None,
        transport: ThreadsTransport = _default_http_transport,
    ) -> "ThreadsClient":
        values = os.environ if environ is None else environ
        token = values.get("THREADS_ACCESS_TOKEN", "").strip()
        if not token:
            raise ThreadsConfigurationError("THREADS_ACCESS_TOKEN 환경변수가 필요합니다.")
        api_base = values.get("THREADS_API_BASE", "https://graph.threads.net").rstrip("/")
        return cls(access_token=token, api_base=api_base, transport=transport)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def get_profile(self) -> ThreadsProfile:
        """GET /me?fields=id,username,name 호출하여 현재 인증된 계정 정보를 조회한다."""
        query = urlencode({"fields": "id,username,name"})
        url = f"{self.api_base}/me?{query}"
        response = self.transport("GET", url, self._headers(), None, self.timeout_seconds)

        profile_id = response.get("id")
        username = response.get("username")
        if not profile_id or not username:
            raise ThreadsAPIError("Threads 프로필 응답에 id와 username이 필요합니다.")
        return ThreadsProfile(
            id=str(profile_id),
            username=str(username),
            name=str(response.get("name")) if response.get("name") is not None else None,
        )

    def publish_text(
        self,
        text: str,
        reply_control: str | None = None,
        topic_tag: str | None = None,
    ) -> ThreadsPublishResult:
        """POST /me/threads로 텍스트 콘텐츠를 단건 게시한다."""
        clean_text = text.strip() if text else ""
        if not clean_text:
            raise ValueError("게시할 Threads 텍스트가 비어 있습니다.")
        if len(clean_text) > 500:
            raise ValueError(f"Threads text exceeds 500 characters: {len(clean_text)}")

        url = f"{self.api_base}/me/threads"
        payload: dict[str, object] = {
            "media_type": "TEXT",
            "text": clean_text,
            "auto_publish_text": "true",
        }
        if reply_control:
            payload["reply_control"] = reply_control
        if topic_tag:
            payload["topic_tag"] = topic_tag

        response = self.transport("POST", url, self._headers(), payload, self.timeout_seconds)
        thread_id = response.get("id")
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise ThreadsAPIError("Threads 게시 응답에 유효한 게시물 id가 없습니다.")
        return ThreadsPublishResult(id=thread_id.strip())

    def publish_video(self, *, video_url: str, caption: str, poll_attempts: int = 12,
                      sleep: Callable[[float], None] = time.sleep) -> ThreadsPublishResult:
        """Create a video container, wait for processing, then publish it."""
        address = urlsplit(video_url)
        if address.scheme != "https" or not address.hostname or address.username or address.password:
            raise ValueError("Threads 영상은 Meta가 접근할 수 있는 HTTPS 주소가 필요합니다.")
        if len(caption) > 500 or not 1 <= poll_attempts <= 30:
            raise ValueError("Threads 설명은 500자 이하, 처리 확인은 1~30회여야 합니다.")
        headers = self._headers()
        def request(stage, method, path, fields):
            try:
                return self.transport(method, f"{self.api_base}/{path}", headers, fields, self.timeout_seconds)
            except ThreadsAPIError as error:
                raise ThreadsAPIError("Threads 요청 실패", stage=stage, code=error.code or "response") from None

        created = request("영상 접수", "POST", "me/threads",
                          {"media_type": "VIDEO", "video_url": video_url, "text": caption})
        container_id = str(created.get("id") or "")
        if not container_id.isascii() or not container_id.isdigit():
            raise ThreadsAPIError("Threads 영상 컨테이너 ID를 확인할 수 없습니다.", stage="영상 접수", code="missing_id")
        for attempt in range(poll_attempts):
            state = request("영상 처리", "GET", f"{container_id}?fields=status", None).get("status")
            if state == "FINISHED":
                break
            if state != "IN_PROGRESS":
                raise ThreadsAPIError("Threads 영상 처리가 실패했거나 상태가 불확실합니다.", stage="영상 처리",
                                      code=state if state in ("ERROR", "EXPIRED", "PUBLISHED") else "unknown_status")
            if attempt + 1 < poll_attempts:
                sleep(5)
        else:
            raise ThreadsAPIError("Threads 영상 처리가 완료되지 않았습니다.", stage="영상 처리", code="timeout")
        published = request("최종 게시", "POST", "me/threads_publish", {"creation_id": container_id})
        post_id = str(published.get("id") or "").strip()
        if not post_id:
            raise ThreadsAPIError("Threads가 게시물 ID를 반환하지 않았습니다.", stage="최종 게시", code="missing_id")
        return ThreadsPublishResult(post_id)

    def get_media_insights(
        self, media_id: str, metrics: Sequence[str] = DEFAULT_INSIGHTS_METRICS
    ) -> Mapping[str, object]:
        """GET /{media_id}/insights?metric=... 호출로 게시물 성과 지표를 조회한다(6-01).

        공식 문서(https://developers.facebook.com/documentation/threads/insights) 기준
        media insights 엔드포인트가 지원하는 metric은 views/likes/replies/reposts/
        quotes/shares다(threads_manage_insights 권한 필요). 이 메서드는 원본 응답을
        그대로 반환하고 정규화하지 않는다 - 정규화는 content_engine.performance.threads의
        책임이다(publish_text가 게시만 하고 검증을 RewriteValidator에 맡기는 것과 동일한
        책임 분리).
        """
        if not media_id:
            raise ValueError("media_id가 필요합니다.")
        query = urlencode({"metric": ",".join(metrics)})
        url = f"{self.api_base}/{media_id}/insights?{query}"
        return self.transport("GET", url, self._headers(), None, self.timeout_seconds)
