"""Persistent, signed public media assets for approved video publishing.

Only MP4 files are accepted. Uploads live on the configured persistent data disk;
public reads require a time-limited HMAC URL so the dashboard itself stays private.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
from io import BytesIO
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import BinaryIO
from urllib.parse import urlencode, urlsplit


ASSET_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
DEFAULT_MAX_BYTES = 100 * 1024 * 1024
MIN_REMAINING_MEDIA_BYTES = 64 * 1024 * 1024
MAX_SIGNED_URL_TTL_SECONDS = 30 * 24 * 60 * 60
MAX_COVER_BYTES = 2 * 1024 * 1024
_INDEX_LOCK = threading.Lock()
_UPLOAD_LOCK = threading.Lock()


def is_public_https_origin(value: str) -> bool:
    """Return whether a configured URL is a plain HTTPS origin usable by media fetchers."""
    try:
        parsed = urlsplit(str(value or "").strip())
        hostname = parsed.hostname
        # Accessing .port validates malformed and out-of-range port numbers.
        parsed.port
    except (TypeError, ValueError):
        return False
    normalized_host = hostname.rstrip(".").lower() if hostname else ""
    if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
        return False
    try:
        address = ipaddress.ip_address(normalized_host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        return False
    return bool(
        parsed.scheme.lower() == "https"
        and hostname
        and not any(char.isspace() for char in parsed.netloc)
        and not parsed.netloc.endswith(":")
        and "@" not in parsed.netloc
        and not parsed.username
        and not parsed.password
        and parsed.path in {"", "/"}
        and not parsed.query
        and not parsed.fragment
    )


class MediaAssetError(ValueError):
    """Invalid, missing, or inaccessible uploaded media asset."""


@dataclass(frozen=True)
class MediaAsset:
    asset_id: str
    filename: str
    size_bytes: int
    created_at: str
    path: Path
    sha256: str | None = None
    sha256_source: str = "upload"
    source_sha256: str = ""
    opening_title: str = ""

    def to_public_dict(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "created_at": self.created_at,
            "sha256": self.sha256,
        }


class MediaAssetStore:
    def __init__(self, data_dir: Path | str, signing_key: str, public_url: str = "",
                 *, allow_private_without_key: bool = False):
        self.data_dir = Path(data_dir)
        self.asset_dir = self.data_dir / "media_assets"
        self.index_path = self.data_dir / "tak_auto_media_assets.json"
        self.signing_key = signing_key.strip()
        self.public_url = public_url.strip()
        if not allow_private_without_key and len(self.signing_key) < 32:
            raise MediaAssetError("TAK_AUTO_MEDIA_SIGNING_KEY는 32자 이상의 비밀값이어야 합니다.")

    def _load_index(self) -> list[dict[str, object]]:
        if not self.index_path.exists():
            return []
        try:
            rows = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise MediaAssetError("미디어 자산 목록을 읽을 수 없습니다.") from None
        if not isinstance(rows, list):
            raise MediaAssetError("미디어 자산 목록 형식이 올바르지 않습니다.")
        return [row for row in rows if isinstance(row, dict)]

    def _save_index(self, rows: list[dict[str, object]]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.data_dir, delete=False) as handle:
                temporary_path = Path(handle.name)
                json.dump(rows, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temporary_path, 0o600)
            except OSError:
                pass
            os.replace(temporary_path, self.index_path)
            temporary_path = None
            try:
                directory_fd = os.open(self.data_dir, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def list_assets(self) -> list[MediaAsset]:
        assets = []
        for row in self._load_index():
            asset_id = str(row.get("asset_id") or "")
            if not ASSET_ID_PATTERN.fullmatch(asset_id):
                continue
            path = self.asset_dir / f"{asset_id}.mp4"
            if not path.is_file():
                continue
            assets.append(MediaAsset(
                asset_id=asset_id,
                filename=str(row.get("filename") or "video.mp4"),
                size_bytes=int(row.get("size_bytes") or path.stat().st_size),
                created_at=str(row.get("created_at") or ""),
                path=path,
                sha256=row.get("sha256"),
                sha256_source=row.get("sha256_source", "upload"),
                source_sha256=row.get("source_sha256", ""),
                opening_title=row.get("opening_title", ""),
            ))
        return sorted(assets, key=lambda asset: asset.created_at, reverse=True)

    def get_asset(self, asset_id: str) -> MediaAsset:
        if not ASSET_ID_PATTERN.fullmatch(str(asset_id or "")):
            raise MediaAssetError("미디어 자산 ID 형식이 올바르지 않습니다.")
        for asset in self.list_assets():
            if asset.asset_id == asset_id:
                return asset
        raise MediaAssetError("미디어 자산을 찾을 수 없습니다.")

    def save_stream(self, stream: BinaryIO, content_length: int, filename: str,
                    *, max_bytes: int = DEFAULT_MAX_BYTES, source_sha256: str = "",
                    opening_title: str = "") -> MediaAsset:
        if content_length <= 0 or content_length > max_bytes:
            raise MediaAssetError(f"MP4 파일 크기는 1~{max_bytes // (1024 * 1024)}MB 범위여야 합니다.")
        safe_name = Path(str(filename or "video.mp4").replace("\\", "/")).name
        safe_name = "".join(char for char in safe_name if char.isprintable())[:160]
        asset = MediaAsset(
            os.urandom(16).hex(), safe_name, content_length, datetime.now(timezone.utc).isoformat(),
            self.asset_dir, source_sha256=source_sha256, opening_title=opening_title,
        )
        with _UPLOAD_LOCK:
            return self._store_stream(stream, asset, max_bytes=max_bytes)[0]

    def restore_stream(self, stream: BinaryIO, manifest: dict) -> tuple[MediaAsset, bool]:
        if not isinstance(manifest, dict):
            raise MediaAssetError("MP4 검증 정보가 올바르지 않습니다.")
        asset_id = manifest.get("asset_id")
        filename = manifest.get("filename")
        size = manifest.get("size_bytes")
        created_at = manifest.get("created_at")
        digest = manifest.get("sha256")
        source = manifest.get("sha256_source")
        if (
            not isinstance(asset_id, str) or not ASSET_ID_PATTERN.fullmatch(asset_id)
            or not isinstance(filename, str) or not 1 <= len(filename) <= 160
            or not filename.isprintable() or "/" in filename or "\\" in filename
            or type(size) is not int
            or not isinstance(created_at, str) or not 1 <= len(created_at) <= 64
            or source not in ("upload", "current-file")
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise MediaAssetError("MP4 검증 정보가 올바르지 않습니다.")
        try:
            if datetime.fromisoformat(created_at).utcoffset() is None:
                raise ValueError
        except ValueError:
            raise MediaAssetError("MP4 등록 시각이 올바르지 않습니다.") from None
        asset = MediaAsset(asset_id, filename, size, created_at, self.asset_dir, digest, source)
        with _UPLOAD_LOCK:
            return self._store_stream(stream, asset, max_bytes=DEFAULT_MAX_BYTES)

    def _store_stream(self, stream: BinaryIO, asset: MediaAsset, *, max_bytes: int) -> tuple[MediaAsset, bool]:
        if not 0 < asset.size_bytes <= max_bytes:
            raise MediaAssetError(f"MP4 파일 크기는 1~{max_bytes // (1024 * 1024)}MB 범위여야 합니다.")
        if not asset.filename.lower().endswith(".mp4"):
            raise MediaAssetError("MP4 파일만 등록할 수 있습니다.")
        self.asset_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(self.asset_dir).free
        if free_bytes - asset.size_bytes < MIN_REMAINING_MEDIA_BYTES:
            raise OSError("insufficient media storage space")
        final_path = self.asset_dir / f"{asset.asset_id}.mp4"
        written = 0
        header = b""
        digest = hashlib.sha256()
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile("wb", dir=self.asset_dir, delete=False) as handle:
                temporary_path = Path(handle.name)
                while written < asset.size_bytes:
                    chunk = stream.read(min(1024 * 1024, asset.size_bytes - written))
                    if not chunk:
                        raise MediaAssetError("업로드된 파일 길이가 Content-Length 또는 검증 정보와 일치하지 않습니다.")
                    if len(header) < 12:
                        header += chunk[:12 - len(header)]
                    handle.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
                if asset.sha256 is not None and stream.read(1):
                    raise MediaAssetError("MP4 파일 길이가 등록 정보와 일치하지 않습니다.")
                handle.flush()
                os.fsync(handle.fileno())
            if len(header) < 12 or header[4:8] != b"ftyp":
                raise MediaAssetError("업로드 파일이 올바른 MP4 컨테이너가 아닙니다.")
            sha256 = digest.hexdigest()
            if asset.sha256 is not None and asset.sha256 != sha256:
                raise MediaAssetError("백업 MP4의 SHA-256이 검증 정보와 일치하지 않습니다.")
            saved = MediaAsset(asset.asset_id, asset.filename, written, asset.created_at, final_path,
                               sha256, asset.sha256_source, asset.source_sha256, asset.opening_title)
            row = saved.to_public_dict()
            if saved.source_sha256:
                row.update(source_sha256=saved.source_sha256, opening_title=saved.opening_title)
            if asset.sha256_source == "current-file":
                row["sha256_source"] = asset.sha256_source
            with _INDEX_LOCK:
                rows = self._load_index()
                registered = [item for item in rows if item.get("asset_id") == asset.asset_id]
                if registered or final_path.exists():
                    if registered == [row] and final_path.is_file():
                        with final_path.open("rb") as existing:
                            if hashlib.file_digest(existing, "sha256").hexdigest() == sha256:
                                return saved, False
                    raise MediaAssetError("같은 MP4 자산 ID가 이미 있어 복구할 수 없습니다.")
                # Link atomically without replacing a file created by another process.
                try:
                    os.link(temporary_path, final_path)
                except FileExistsError:
                    raise MediaAssetError("같은 MP4 자산 ID가 이미 있어 복구할 수 없습니다.") from None
                try:
                    directory_fd = os.open(self.asset_dir, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
                try:
                    self._save_index([*rows, row])
                except Exception:
                    final_path.unlink(missing_ok=True)
                    raise
            return saved, True
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _signature(self, asset_id: str, expires_at: int) -> str:
        if len(self.signing_key) < 32:
            raise MediaAssetError("TAK_AUTO_MEDIA_SIGNING_KEY는 32자 이상의 비밀값이어야 합니다.")
        message = f"{asset_id}:{expires_at}".encode("ascii")
        return hmac.new(self.signing_key.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def save_cover(self, asset_id: str, data: bytes) -> str:
        from PIL import Image, ImageOps, UnidentifiedImageError

        self.get_asset(asset_id)
        if not 0 < len(data) <= MAX_COVER_BYTES:
            raise MediaAssetError("썸네일은 2MB 이하 JPG 또는 PNG를 선택하세요.")
        try:
            with Image.open(BytesIO(data), formats=["JPEG", "PNG"]) as source:
                if min(source.size) < 640 or source.width * source.height > 16_000_000:
                    raise MediaAssetError("썸네일은 가로와 세로가 각각 640픽셀 이상이어야 합니다.")
                image = ImageOps.exif_transpose(source).convert("RGB")
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError):
            raise MediaAssetError("썸네일 이미지를 열 수 없습니다. JPG 또는 PNG를 확인하세요.") from None
        image.thumbnail((2160, 3840))
        out = BytesIO()
        image.save(out, format="JPEG", quality=88, optimize=True)
        encoded = out.getvalue()
        if len(encoded) > MAX_COVER_BYTES:
            raise MediaAssetError("썸네일을 2MB 이하로 줄여 다시 등록하세요.")
        cover_id = hashlib.sha256(encoded).hexdigest()
        directory = self.asset_dir
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{asset_id}-{cover_id}.jpg"
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
        try:
            temporary.write_bytes(encoded)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return cover_id

    def cover_bytes(self, asset_id: str, cover_id: str) -> bytes:
        if not ASSET_ID_PATTERN.fullmatch(asset_id) or not re.fullmatch(r"[0-9a-f]{64}", cover_id):
            raise MediaAssetError("썸네일 등록 정보를 확인할 수 없습니다.")
        try:
            with (self.asset_dir / f"{asset_id}-{cover_id}.jpg").open("rb") as handle:
                data = handle.read(MAX_COVER_BYTES + 1)
        except OSError:
            raise MediaAssetError("등록한 썸네일을 다시 선택하세요.") from None
        if len(data) > MAX_COVER_BYTES or hashlib.sha256(data).hexdigest() != cover_id:
            raise MediaAssetError("썸네일이 변경됐습니다. 다시 등록하세요.")
        return data

    def signed_url(self, asset_id: str, *, ttl_seconds: int = 48 * 60 * 60,
                   now: int | None = None, cover_id: str = "") -> str:
        self.get_asset(asset_id)
        if cover_id:
            self.cover_bytes(asset_id, cover_id)
        if not self.public_url:
            raise MediaAssetError("TAK_AUTO_PUBLIC_URL이 설정되지 않았습니다.")
        if not is_public_https_origin(self.public_url):
            raise MediaAssetError("공개 미디어 URL에는 도메인만 포함된 HTTPS 주소가 필요합니다.")
        if ttl_seconds < 60 or ttl_seconds > MAX_SIGNED_URL_TTL_SECONDS:
            raise MediaAssetError("미디어 URL 유효기간은 1분~30일 범위여야 합니다.")
        issued = int(datetime.now(timezone.utc).timestamp()) if now is None else int(now)
        expires_at = issued + ttl_seconds
        signature = self._signature(f"{asset_id}:{cover_id}" if cover_id else asset_id, expires_at)
        query = urlencode({"expires": expires_at, "signature": signature})
        path = f"covers/{asset_id}/{cover_id}.jpg" if cover_id else f"assets/{asset_id}"
        return f"{self.public_url.rstrip('/')}/media/{path}?{query}"

    def resolve_signed(self, asset_id: str, expires: str, signature: str,
                       *, now: int | None = None, cover_id: str = "") -> MediaAsset | bytes:
        if not ASSET_ID_PATTERN.fullmatch(str(asset_id or "")):
            raise MediaAssetError("미디어 자산 ID 형식이 올바르지 않습니다.")
        try:
            expires_at = int(expires)
        except (TypeError, ValueError, OverflowError):
            raise MediaAssetError("미디어 URL 만료 정보가 올바르지 않습니다.") from None
        current = int(datetime.now(timezone.utc).timestamp()) if now is None else int(now)
        if expires_at <= current or expires_at > current + MAX_SIGNED_URL_TTL_SECONDS:
            raise MediaAssetError("미디어 URL이 만료되었거나 유효기간이 올바르지 않습니다.")
        if not isinstance(signature, str) or re.fullmatch(r"[0-9a-f]{64}", signature) is None:
            raise MediaAssetError("미디어 URL 서명을 확인할 수 없습니다.")
        if cover_id and not re.fullmatch(r"[0-9a-f]{64}", cover_id):
            raise MediaAssetError("썸네일 등록 정보를 확인할 수 없습니다.")
        expected = self._signature(f"{asset_id}:{cover_id}" if cover_id else asset_id, expires_at)
        if not hmac.compare_digest(expected, signature):
            raise MediaAssetError("미디어 URL 서명을 확인할 수 없습니다.")
        return self.cover_bytes(asset_id, cover_id) if cover_id else self.get_asset(asset_id)
