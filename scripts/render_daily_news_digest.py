#!/usr/bin/env python3
"""Render a today's finalized news brief as one or two silent Shorts previews.

This local command never uploads, publishes, or calls an external API.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from content_engine.news_digest_shorts import (
    NewsDigestPlanError, build_news_digest_storyboard, video_to_shorts_script,
)
from content_engine.shorts_renderer import ShortsRenderError, render_shorts_video


def render_brief(input_path: Path, output_dir: Path, *, ffmpeg_path: str = "ffmpeg", narrated: bool = False) -> list[Path]:
    finalized = json.loads(input_path.read_text(encoding="utf-8"))
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    plan = build_news_digest_storyboard(finalized, today=today)
    if plan["needs_shortening_count"]:
        raise NewsDigestPlanError(
            f"제목·요약 {plan['needs_shortening_count']}건이 영상 카드에 너무 깁니다. "
            "확정 요약을 수정한 뒤 다시 내려받으세요."
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    targets = [(output_dir / f"daily-news-{today.isoformat()}-part-{video['part']}.mp4",
                output_dir / f"daily-news-{today.isoformat()}-part-{video['part']}.txt")
               for video in plan["videos"]]
    if any(path.exists() for pair in targets for path in pair):
        raise NewsDigestPlanError("같은 날짜의 영상 파일이 이미 있습니다. 기존 파일을 확인하세요.")
    with tempfile.TemporaryDirectory(prefix="tak-news-render-", dir=output_dir) as temporary:
        temporary_dir = Path(temporary)
        for video, (video_target, caption_target) in zip(plan["videos"], targets):
            script = video_to_shorts_script(video)
            staged_video = temporary_dir / video_target.name
            if narrated:
                from content_engine.narrated_news import render_narrated_news
                render_narrated_news(video, staged_video, ffmpeg_path)
            else:
                render_shorts_video(script, staged_video, ffmpeg_path=ffmpeg_path, card_duration_seconds=10)
            caption = video["title"] + "\n\n" + "\n\n".join(
                f"{story['number']}. {story['headline']}\n{story['narration_draft']}\n원문: {story['source_url']}\n발행일: {story['published']}"
                for story in video["stories"]
            ) + "\n"
            (temporary_dir / caption_target.name).write_text(caption, encoding="utf-8")
        for video_target, caption_target in targets:
            (temporary_dir / video_target.name).replace(video_target)
            (temporary_dir / caption_target.name).replace(caption_target)
    return [pair[0] for pair in targets]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="오늘의 확정 뉴스 JSON")
    parser.add_argument("--output-dir", type=Path, required=True, help="MP4와 출처 설명문 저장 폴더")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="로컬 ffmpeg 실행 파일")
    parser.add_argument("--narrated", action="store_true", help="Windows 한국어 음성으로 뉴스 브리핑 제작")
    args = parser.parse_args(argv)
    try:
        outputs = render_brief(args.input, args.output_dir, ffmpeg_path=args.ffmpeg, narrated=args.narrated)
    except (OSError, ValueError, ShortsRenderError, json.JSONDecodeError) as error:
        print(f"영상 미리보기 생성 실패: {error}", file=sys.stderr)
        return 1
    for output in outputs:
        print(f"뉴스 쇼츠 MP4: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
