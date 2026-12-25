"""Public TikTok video publishing through an authenticated Buffer channel."""
from base64 import b64encode
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .social_oauth import TOKEN_FILE_NAME
from .social_oauth_storage import open_social_token_vault


class BufferError(RuntimeError):
    pass


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(key, url, body, headers):
    request = Request(url, data=body, headers={**headers, "Authorization": "Bearer " + key,
                                             "Accept": "application/json", "User-Agent": "TAK-AUTO/1.0"}, method="POST")
    try:
        with build_opener(_NoRedirects()).open(request, timeout=45) as response:
            data = json.loads(response.read(1_000_001))
    except HTTPError as error:
        with error:
            if error.code == 401:
                raise BufferError("Buffer가 API 키를 거부했습니다 (401). 발급한 원본 키와 만료일을 확인하세요.") from None
            if error.code == 403:
                if "insufficient_scope" in error.headers.get("WWW-Authenticate", ""):
                    raise BufferError("Buffer 키 권한이 부족합니다 (403). 계정 조회, 게시물 읽기·쓰기, 미디어 업로드 권한을 확인하세요.") from None
                if "text/html" in error.headers.get("Content-Type", ""):
                    raise BufferError("Buffer가 탁자동 서버의 요청을 차단했습니다 (403). 계정 권한과 별도로 접속 상태를 확인하세요.") from None
                raise BufferError("Buffer가 요청을 거부했습니다 (403). 계정 및 채널 접근 권한을 확인하세요.") from None
            if error.code == 429:
                raise BufferError("Buffer 요청 한도에 도달했습니다 (429). 사용량을 확인하세요.") from None
            raise BufferError(f"Buffer 응답 오류 ({error.code})") from None
    except (OSError, ValueError):
        raise BufferError("Buffer 응답을 확인할 수 없습니다.") from None
    if not isinstance(data, dict) or data.get("errors"):
        raise BufferError("Buffer 요청을 확인할 수 없습니다. 연결과 권한을 확인하세요.")
    return data


class BufferTikTok:
    def __init__(self, key):
        if "•" in key or "…" in key or "<redacted>" in key or "***" in key:
            raise ValueError("가려진 키가 입력됐습니다. Buffer에서 원본 API 키를 복사해 주세요.")
        if not re.fullmatch(r"[\x21-\x7e]{16,1024}", key):
            raise ValueError("Buffer API 키를 확인하세요.")
        self.key = key

    def query(self, query, **variables):
        body = json.dumps({"query": query, "variables": variables}).encode()
        result = _request(self.key, "https://api.buffer.com", body, {"Content-Type": "application/json"})
        if not isinstance(result.get("data"), dict):
            raise BufferError("Buffer 연결 정보를 확인할 수 없습니다.")
        return result["data"]

    def channel(self, username):
        username = username.strip().lstrip("@").lower()
        if not re.fullmatch(r"[a-z0-9_.]{1,24}", username):
            raise ValueError("TikTok 사용자 이름을 입력하세요.")
        orgs = self.query("query { account { organizations { id } } }")["account"]["organizations"]
        matches = []
        for org in orgs:
            channels = self.query("""query($org: OrganizationId!) {
                channels(input: {organizationId: $org}) {
                    id name service isDisconnected isLocked isQueuePaused allowedActions
                }
            }""", org=org["id"])["channels"]
            for channel in channels:
                if channel["service"] != "tiktok" or channel["name"].lstrip("@").lower() != username:
                    continue
                if (channel["isDisconnected"] or channel["isLocked"] or channel["isQueuePaused"]
                        or "scheduleUpdates" not in channel["allowedActions"]):
                    raise BufferError("Buffer에서 TikTok 채널 상태와 게시 권한을 확인하세요.")
                matches.append({"username": username, "channel": channel["id"], "org": org["id"]})
        if len(matches) != 1:
            raise BufferError("Buffer에서 해당 TikTok 채널 한 개를 연결한 후 다시 시도하세요.")
        return matches[0]

    def upload(self, clip: Path, org):
        size = clip.stat().st_size
        if not 0 < size <= 100_000_000:
            raise ValueError("Buffer에는 100MB 이하 MP4를 선택하세요.")
        encoded_org = b64encode(org.encode()).decode()
        filename = b64encode(b"clip.mp4").decode()
        headers = {"Tus-Resumable": "1.0.0", "Content-Type": "application/offset+octet-stream",
                   "Upload-Length": str(size), "Upload-Metadata": f"filename {filename},organizationId {encoded_org}"}
        asset = _request(self.key, "https://uploads.buffer.com/uploads", clip.read_bytes(), headers)
        if asset.get("status") != "ready" or asset.get("type") != "video" or not asset.get("id"):
            raise BufferError("Buffer에서 영상 처리를 확인할 수 없습니다.")
        return asset["id"]

    def publish(self, clip, channel, caption, *, ai, on_initialized, publish_at=""):
        if self.channel(channel["username"]) != channel:
            raise BufferError("Buffer 채널이 변경됐습니다. 다시 연결하세요.")
        asset = self.upload(clip, channel["org"])
        body = {"channelId": channel["channel"], "text": caption, "schedulingType": "automatic",
                "mode": "shareNow", "assets": [{"video": {"id": asset}}],
                "metadata": {"tiktok": {"isAiGenerated": ai, "isBrandOrganic": False, "isBrandedContent": False}}}
        if publish_at:
            from datetime import datetime, timezone
            if datetime.fromisoformat(publish_at.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                raise BufferError("예약 시간이 지났습니다. 다시 검토하세요.")
            body.update(mode="customScheduled", dueAt=publish_at)
        result = self.query("""mutation($input: CreatePostInput!) {
            createPost(input: $input) {
                __typename
                ... on PostActionSuccess { post { id } }
                ... on MutationError { message }
            }
        }""", input=body)["createPost"]
        if result.get("__typename") != "PostActionSuccess" or not result.get("post", {}).get("id"):
            raise BufferError("Buffer 게시 접수를 확인할 수 없습니다.")
        post_id = result["post"]["id"]
        on_initialized(post_id)
        return self.status(post_id, channel, publish_at=publish_at)

    def status(self, post_id, channel, *, publish_at=""):
        post = self.query("""query($id: PostId!) {
            post(input: {id: $id}) { id channelId channelService schedulingType status externalLink dueAt }
        }""", id=post_id)["post"]
        if (post["id"] != post_id or post["channelId"] != channel["channel"]
                or post["channelService"] != "tiktok" or post["schedulingType"] != "automatic"):
            raise BufferError("Buffer 게시 대상과 방식이 일치하지 않습니다.")
        state = {"sent": "posted", "error": "failed", "sending": "processing",
                 "scheduled": "processing"}.get(post["status"], "check_provider")
        row = {"id": post_id, "state": state, "direct": True}
        if publish_at and post["status"] == "scheduled":
            from datetime import datetime
            due = str(post.get("dueAt") or "").replace("Z", "+00:00")
            if due and datetime.fromisoformat(due) == datetime.fromisoformat(publish_at.replace("Z", "+00:00")):
                row["state"] = "scheduled"
            else:
                row["state"] = "check_provider"
        link = post.get("externalLink") or ""
        if state == "posted" and re.fullmatch(r"https://www\.tiktok\.com/@" + re.escape(channel["username"])
                                              + r"/video/\d+/?", link, re.I):
            row["url"] = link
        return row


def _vault(data_dir):
    return open_social_token_vault(data_dir / TOKEN_FILE_NAME, os.getenv("TAK_AUTO_OAUTH_ENCRYPTION_KEY", ""))


def connect(data_dir, key, username):
    client = BufferTikTok(key)
    channel = client.channel(username)
    _vault(data_dir).save_buffer_connection(key, channel)
    return channel


def connection(data_dir):
    record = _vault(data_dir).read_buffer_connection()
    if not record:
        return None, None
    try:
        return BufferTikTok(record["key"]), record["channel"]
    except (ValueError, KeyError, TypeError):
        raise BufferError("Buffer 연결을 다시 확인하세요.") from None
