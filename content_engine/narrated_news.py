"""Compose a Korean narrated vertical news bulletin using the local Windows voice."""
from pathlib import Path
import subprocess
import wave
from urllib.parse import urlsplit

from PIL import Image, ImageDraw
from .shorts_renderer import (
    SANS_FONT_CANDIDATES, SANS_REGULAR_FONT_CANDIDATES, ShortsRenderError,
    _find_font, _wrap_by_pixel_width,
)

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
    $speech.Rate = 1
    $speech.SetOutputToWaveFile((Join-Path $PWD 'voice.wav'))
    $speech.Speak([IO.File]::ReadAllText((Join-Path $PWD 'voice.txt')))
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
        if len(lines) * spacing <= height:
            for line in lines:
                draw.text((56, y), line, fill=color, font=font, anchor="lt")
                y += spacing
            return
    raise ShortsRenderError("뉴스 자막이 화면보다 깁니다. 요약을 줄여 주세요.")


def render_narrated_news(video, target, ffmpeg):
    directory = target.parent.resolve()
    stories = video["stories"]
    clips = []
    for index, story in enumerate(stories):
        scene = directory / f"scene-{video['part']}-{index}"
        scene.mkdir()
        voice_text = story["headline"].rstrip(".?!") + ". " + story["narration_draft"]
        (scene / "voice.txt").write_text(voice_text, encoding="utf-8")
        run_command(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", VOICE_COMMAND], scene)
        with wave.open(str(scene / "voice.wav"), "rb") as audio:
            duration = audio.getnframes() / audio.getframerate() + 0.45
        image = Image.new("RGB", (720, 1280), "#0C2635")
        draw = ImageDraw.Draw(image)
        mint = "#8AF3CF"
        small = _find_font(SANS_FONT_CANDIDATES, 26)
        draw.text((56, 112), video["title"].split()[0], font=small, fill=mint)
        draw.text((56, 176), "오늘의 뉴스", font=_find_font(SANS_FONT_CANDIDATES, 35), fill="white")
        for n in range(len(stories)):
            width = 545 // len(stories)
            draw.rectangle((56+n*width, 253, 50+(n+1)*width, 259), fill=mint if n <= index else "#45606F")
        text_block(draw, story["headline"], 314, 330, 65, SANS_FONT_CANDIDATES, "white")
        draw.rectangle((0, 675, 720, 1280), fill="#F3F1EA")
        text_block(draw, story["narration_draft"], 737, 325, 41, SANS_REGULAR_FONT_CANDIDATES, "#102E3D")
        draw.text((56, 1090), urlsplit(story["source_url"]).hostname, font=small, fill="#345665")
        image.save(scene / "card.png")
        run_command([ffmpeg, "-v", "error", "-loop", "1", "-framerate", "24", "-i", "card.png",
                     "-i", "voice.wav", "-af", "apad", "-t", f"{duration:.3f}", "-c:v", "libx264",
                     "-tune", "stillimage", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-ar", "44100", "clip.mp4"], scene)
        clips.append(f"file '{scene.name}/clip.mp4'")
    listing = directory / "narration-clips.txt"
    listing.write_text("\n".join(clips), encoding="utf-8")
    run_command([ffmpeg, "-v", "error", "-f", "concat", "-safe", "0", "-i", listing.name,
                 "-c", "copy", "-movflags", "+faststart", target.name], directory)
