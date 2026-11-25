#!/usr/bin/env python3
"""Restore a TAK AUTO MP4 backup into an offline dashboard data directory."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_engine.media_assets import MediaAssetError, MediaAssetStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path, help="Data directory of the stopped dashboard")
    parser.add_argument("--manifest", required=True, type=Path, help="Downloaded MP4 verification JSON")
    parser.add_argument("--video", required=True, type=Path, help="Downloaded MP4 file")
    args = parser.parse_args(argv)
    if not args.data_dir.is_dir():
        parser.error("복구 대상 데이터 디렉터리가 존재해야 합니다.")
    try:
        with args.manifest.open("rb") as manifest_file:
            raw = manifest_file.read(8193)
        if len(raw) > 8192:
            raise MediaAssetError("MP4 검증 정보가 8KiB 제한을 초과했습니다.")
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise MediaAssetError("MP4 검증 JSON을 읽을 수 없습니다.") from None
        store = MediaAssetStore(args.data_dir, os.getenv("TAK_AUTO_MEDIA_SIGNING_KEY", ""))
        with args.video.open("rb") as video:
            asset, created = store.restore_stream(video, manifest)
    except MediaAssetError as error:
        parser.exit(1, f"{error}\n")
    except OSError:
        parser.exit(1, "MP4 복구 파일을 읽거나 저장할 수 없습니다.\n")
    print(json.dumps({"asset_id": asset.asset_id, "sha256": asset.sha256, "restored": created}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
