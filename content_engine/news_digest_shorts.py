"""Build a source-linked Shorts storyboard from a finalized daily news brief.

This is an editorial handoff only. It does not render video or publish content.
"""

from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

from content_engine.shorts_script import ShortsScript


class NewsDigestPlanError(ValueError):
    """The daily brief cannot be handed to video production safely."""


def build_news_digest_storyboard(finalized: dict, *, today: date) -> dict:
    """Split 5–10 verified summaries into one or two reviewable Shorts scripts."""
    if not isinstance(finalized, dict) or finalized.get("date") != today.isoformat():
        raise NewsDigestPlanError("오늘 확정한 뉴스 요약이 필요합니다.")
    entries = finalized.get("entries")
    if not isinstance(entries, list) or not 5 <= len(entries) <= 10:
        raise NewsDigestPlanError("확정한 뉴스는 5~10개여야 합니다.")
    source_urls = set()
    stories = []
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise NewsDigestPlanError("뉴스 요약 형식이 올바르지 않습니다.")
        title = str(entry.get("title") or "").strip()
        summary = str(entry.get("summary") or "").strip()
        source = str(entry.get("source_url") or "").strip()
        published = str(entry.get("published") or "").strip()
        try:
            parsed = urlparse(source)
            source_is_direct_https = (
                parsed.scheme == "https" and bool(parsed.hostname)
                and not parsed.username and not parsed.password
                and parsed.hostname.lower().rstrip(".") not in {"news.google.com", "news.ycombinator.com"}
            )
        except ValueError:
            source_is_direct_https = False
        try:
            published_day = date.fromisoformat(published)
            recent = 0 <= (today - published_day).days <= 7
        except ValueError:
            recent = False
        if not title or not summary or not source_is_direct_https or not recent:
            raise NewsDigestPlanError(f"{index}번 뉴스의 제목·요약·원문·발행일을 확인하세요.")
        if source in source_urls:
            raise NewsDigestPlanError("같은 원문 기사가 중복되었습니다.")
        source_urls.add(source)
        stories.append({
            "number": index, "headline": title, "narration_draft": summary,
            "source_url": source, "published": published,
            "needs_shortening": len(summary) > 80 or len(title) > 70 or len(title) + len(summary) > 110,
        })
    groups = [stories] if len(stories) <= 5 else [stories[: (len(stories) + 1) // 2], stories[(len(stories) + 1) // 2 :]]
    videos = []
    for number, group in enumerate(groups, 1):
        videos.append({
            "part": number, "title": f"오늘의 1분뉴스 | {today.isoformat()}" + (f" {number}/{len(groups)}" if len(groups) > 1 else ""),
            "opening": f"오늘 확인한 뉴스 {group[0]['number']}번부터 {group[-1]['number']}번까지 전해드립니다.",
            "stories": group,
            "closing": "자세한 내용과 최신 정보는 각 기사 원문에서 확인해 주세요.",
        })
    return {
        "date": today.isoformat(), "status": "review_required_before_video",
        "video_count": len(videos), "story_count": len(stories), "videos": videos,
        "needs_shortening_count": sum(story["needs_shortening"] for story in stories),
    }


def video_to_shorts_script(video: dict) -> ShortsScript:
    """Turn a reviewed storyboard part into a silent card-video input."""
    if any(story.get("needs_shortening") for story in video["stories"]):
        raise NewsDigestPlanError("긴 제목·요약을 영상용으로 줄인 뒤 다시 확정하세요.")
    return ShortsScript(
        title=video["title"], subtitle="원문 확인 뉴스 요약",
        cards=tuple(f"{story['number']}. {story['headline']}\n{story['narration_draft']}" for story in video["stories"]),
        takeaway="기사별 원문 주소는 영상 설명란에서 확인하세요.", brand="탁자동",
    )
