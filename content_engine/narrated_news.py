"""Render a vertical headline bulletin with optional Korean narration."""
from pathlib import Path
import os
import subprocess
import wave
from xml.sax.saxutils import escape
from urllib.parse import urlsplit

from PIL import Image, ImageDraw
from .shorts_renderer import (
    SANS_FONT_CANDIDATES, SANS_REGULAR_FONT_CANDIDATES, ShortsRenderError,
    _find_font, _wrap_by_pixel_width,
)

SOURCE_NAMES = {"www.yna.co.kr": "연합뉴스", "news.sbs.co.kr": "SBS", "www.khan.co.kr": "경향신문"}
HEADLINE_LEFT = 37
HEADLINE_RIGHT = 624
HEADLINE_TOP = 174
HEADLINE_STEP = 87
ACTIVE_HEADLINE = "#FFE09A"
VOICE_COMMAND = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$speech = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voice = $speech.GetInstalledVoices() | Where-Object {
        $_.Enabled -and $_.VoiceInfo.Culture.Name -eq 'ko-KR'
    } | Select-Object -First 1
    if (-not $voice) { throw 'Install a Korean Windows speech voice.' }
    $speech.SelectVoice($voice.VoiceInfo.Name)
    $speech.Rate = 0
    $speech.SetOutputToWaveFile((Join-Path $PWD 'voice.wav'))
    $speech.SpeakSsml([IO.File]::ReadAllText((Join-Path $PWD 'voice.ssml')))
} finally { $speech.Dispose() }
"""


def run_command(args, directory):
    result = subprocess.run(args, cwd=directory, capture_output=True)
    if result.returncode:
        raise ShortsRenderError(result.stderr.decode(errors="replace")[-900:])


def text_block(draw, text, y, height, size, fonts, color):
    for points in range(size, 23, -2):
        font = _find_font(fonts, points)
        lines = _wrap_by_pixel_width(draw, " ".join(text.split()), font, 528)
        spacing = int(points * 1.45)
        last_line_is_short = len(lines) > 1 and draw.textlength(lines[-1], font=font) < 130
        if len(lines) * spacing <= height and (not last_line_is_short or points <= size - 10):
            for line in lines:
                draw.text((65, y), line, fill=color, font=font, anchor="lt")
                y += spacing
            return
    raise ShortsRenderError("뉴스 자막이 화면보다 깁니다. 요약을 줄여 주세요.")


def spoken_korean(text):
    words = {
        "㎝": " 센티미터", "㎞": " 킬로미터", "℃": " 도", "%": " 퍼센트",
        "AI": "에이아이", "ETF": "이티에프", "HBM": "에이치비엠", "GDP": "지디피",
        "…": ". ", "→": "에서 ", "·": ", ",
    }
    for written, spoken in words.items():
        text = text.replace(written, spoken)
    text = text.strip().rstrip(".?!")
    for original, replacement in (("하겠다", "할 것으로 보입니다"), ("내리겠다", "내릴 것으로 보입니다"),
                                  ("되겠다", "될 것으로 보입니다")):
        if text.endswith(original):
            if original != "다":
                text = text[:-len(original)] + replacement
            break
    return text + "."


def headline_layout(draw, title, width):
    normalized = " ".join(title.split())
    for points, max_lines in ((33, 2), (30, 2), (26, 3)):
        font = _find_font(SANS_FONT_CANDIDATES, points)
        lines = _wrap_by_pixel_width(draw, normalized, font, width)
        if len(lines) <= max_lines:
            return font, lines, 24 if max_lines == 3 else points + 1
    last = lines[2].rstrip()
    while last and draw.textlength(last + "…", font=font) > width:
        last = last[:-1].rstrip()
    return font, [*lines[:2], last + "…"], 24


def render_news_card(stories, *, day, index):
    """Keep the bulletin's headline order fixed while moving its focus and explanation."""
    image = Image.new("RGB", (720, 1280), "#13253B")
    draw = ImageDraw.Draw(image)
    heading = _find_font(SANS_FONT_CANDIDATES, 45)
    small = _find_font(SANS_FONT_CANDIDATES, 23)
    draw.text((40, 81), "오늘의 1분뉴스", font=heading, fill="#FCFAF4", anchor="lt")
    draw.text((618, 135), day, font=small, fill="#C7D8EA", anchor="rt")
    for position, item in enumerate(stories):
        top = HEADLINE_TOP + position * HEADLINE_STEP
        active = position == index
        background = ACTIVE_HEADLINE if active else "#203853"
        foreground = "#192D42" if active else "#F5F7FA"
        draw.rounded_rectangle((HEADLINE_LEFT, top, HEADLINE_RIGHT, top + 78), radius=13, fill=background)
        draw.text((63, top + 39), f"{item['number']:02d}", font=small,
                  fill="#694807" if active else "#ADCAED", anchor="mm")
        headline, lines, spacing = headline_layout(draw, item["headline"], 520)
        for row, line in enumerate(lines):
            y = top + 39 + (row - (len(lines) - 1) / 2) * spacing
            draw.text((100, y), line, font=headline, fill=foreground, anchor="lm")

    story = stories[index]
    draw.rounded_rectangle((37, 720, 624, 1103), radius=20, fill="#F5F8FC")
    draw.text((65, 748), f"{story['number']:02d}  상세 요약", font=small, fill="#254C76", anchor="lt")
    text_block(draw, story["narration_draft"], 794, 257, 40, SANS_REGULAR_FONT_CANDIDATES, "#15283F")
    source = urlsplit(story["source_url"]).hostname or ""
    source_label = f"출처  {SOURCE_NAMES.get(source, source)}"
    for point in range(22, 14, -1):
        source_font = _find_font(SANS_REGULAR_FONT_CANDIDATES, point)
        if draw.textlength(source_label, font=source_font) <= 525:
            draw.text((65, 1068), source_label, font=source_font, fill="#34536A", anchor="lt")
            break
    return image


def render_news_video(video, target, ffmpeg, *, narrated):
    directory = target.parent.resolve()
    stories = video["stories"]
    day = video["title"].split(" | ")[-1].split()[0]
    clips = []
    for index, story in enumerate(stories):
        scene = directory / f"scene-{video['part']}-{index}"
        scene.mkdir()
        render_news_card(stories, day=day, index=index).save(scene / "card.png")
        audio_options = ["-an"]
        duration = 10.0
        if narrated:
            duration = render_news_narration(story["narration_draft"], scene, ffmpeg)
            audio_options = ["-i", "voice.wav", "-af", "highpass=f=75,loudnorm=I=-16:TP=-2:LRA=9,apad",
                             "-c:a", "aac", "-ar", "44100"]
        run_command([ffmpeg, "-v", "error", "-loop", "1", "-framerate", "24", "-i", "card.png", *audio_options,
                     "-t", f"{duration:.3f}", "-c:v", "libx264", "-tune", "stillimage",
                     "-preset", "veryfast", "-pix_fmt", "yuv420p", "clip.mp4"], scene)
        clips.append(f"file '{scene.name}/clip.mp4'")
    listing = directory / "narration-clips.txt"
    listing.write_text("\n".join(clips), encoding="utf-8")
    run_command([ffmpeg, "-v", "error", "-f", "concat", "-safe", "0", "-i", listing.name,
                 "-c", "copy", "-movflags", "+faststart", target.name], directory)


def render_news_narration(text, scene, ffmpeg):
    summary = spoken_korean(text)
    neural_voice = os.getenv("TAK_AUTO_NEWS_VOICE", "").strip()
    if neural_voice:
        if not neural_voice.startswith("ko-KR-"):
            raise ShortsRenderError("뉴스 내레이션은 한국어 음성을 지정하세요.")
        try:
            from edge_tts import Communicate
            Communicate(summary, neural_voice, rate="+4%").save_sync(str(scene / "voice.mp3"))
        except Exception as error:
            raise ShortsRenderError(f"한국어 신경망 음성 생성 실패: {type(error).__name__}") from error
        run_command([ffmpeg, "-v", "error", "-i", "voice.mp3", "voice.wav"], scene)
    else:
        voice = (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="ko-KR">'
            f'<s>{escape(summary)}</s></speak>'
        )
        (scene / "voice.ssml").write_text(voice, encoding="utf-8")
        run_command(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", VOICE_COMMAND], scene)
    with wave.open(str(scene / "voice.wav"), "rb") as audio:
        return max(5.0, audio.getnframes() / audio.getframerate() + 0.55)
