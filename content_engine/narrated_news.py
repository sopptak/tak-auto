"""Compose a Korean narrated vertical news bulletin using the local Windows voice."""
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
        lines = _wrap_by_pixel_width(draw, text, font, 545)
        spacing = int(points * 1.45)
        last_line_is_short = len(lines) > 1 and draw.textlength(lines[-1], font=font) < 130
        if len(lines) * spacing <= height and (not last_line_is_short or points <= size - 10):
            for line in lines:
                draw.text((56, y), line, fill=color, font=font, anchor="lt")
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


def render_news_card(story, *, day, index, count):
    """Render one readable story, keeping captions clear of the Shorts controls."""
    image = Image.new("RGB", (720, 1280), "#0B1726")
    draw = ImageDraw.Draw(image)
    accent = "#78E9CE"
    small = _find_font(SANS_FONT_CANDIDATES, 27)
    draw.text((56, 108), f"{day}  KST", font=small, fill="#C7D7E6")
    draw.text((56, 171), "오늘의 1분뉴스", font=small, fill=accent, anchor="ls")
    draw.text((566, 171), f"{index + 1:02d}/{count:02d}", font=small, fill=accent, anchor="rs")
    width = 520 // count
    for segment in range(count):
        left = 56 + segment * width
        draw.rounded_rectangle((left, 219, left + width - 7, 226), radius=3,
                               fill=accent if segment <= index else "#3D526A")
    text_block(draw, story["headline"], 265, 350, 61, SANS_FONT_CANDIDATES, "#FFFFFF")
    draw.rounded_rectangle((35, 645, 613, 1090), radius=27, fill="#F2F7FA")
    draw.text((56, 677), "핵심 요약", font=small, fill="#21415C")
    text_block(draw, story["narration_draft"], 733, 267, 43, SANS_REGULAR_FONT_CANDIDATES, "#14283A")
    source = urlsplit(story["source_url"]).hostname
    draw.text((56, 1032), f"출처  {SOURCE_NAMES.get(source, source)}", font=small, fill="#34536A")
    return image


def render_narrated_news(video, target, ffmpeg):
    directory = target.parent.resolve()
    stories = video["stories"]
    day = video["title"].split(" | ")[-1].split()[0]
    clips = []
    for index, story in enumerate(stories):
        scene = directory / f"scene-{video['part']}-{index}"
        scene.mkdir()
        summary = spoken_korean(story["narration_draft"])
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
            duration = max(5.0, audio.getnframes() / audio.getframerate() + 0.55)
        render_news_card(story, day=day, index=index, count=len(stories)).save(scene / "card.png")
        run_command([ffmpeg, "-v", "error", "-loop", "1", "-framerate", "24", "-i", "card.png",
                     "-i", "voice.wav", "-af", "highpass=f=75,loudnorm=I=-16:TP=-2:LRA=9,apad", "-t", f"{duration:.3f}", "-c:v", "libx264",
                     "-tune", "stillimage", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-ar", "44100", "clip.mp4"], scene)
        clips.append(f"file '{scene.name}/clip.mp4'")
    listing = directory / "narration-clips.txt"
    listing.write_text("\n".join(clips), encoding="utf-8")
    run_command([ffmpeg, "-v", "error", "-f", "concat", "-safe", "0", "-i", listing.name,
                 "-c", "copy", "-movflags", "+faststart", target.name], directory)
