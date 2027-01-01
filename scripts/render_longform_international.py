"""Render private localized MP4s. This runner never uploads to YouTube."""
import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

import render_longform_review as common
import longform_international_layout as layout

AUDIENCE = "tak-auto-longform-international"
LANGS = {
    # voice, minimum, maximum, storage cap; short editions have margin below 15m.
    "ja": ("ja-JP-KeitaNeural", 1800, 3600, 30*1024*1024),
    "zh_TW": ("zh-TW-YunJheNeural", 1800, 3600, 30*1024*1024),
    "en": ("en-US-GuyNeural", 600, 900, 14*1024*1024),
    "es": ("es-MX-JorgeNeural", 600, 900, 14*1024*1024),
    "hi": ("Kokoro-82M-hm_omega", 600, 900, 14 * 1024 * 1024),
    "id": ('id-ID-ArdiNeural', 600, 900, 14680064),
    "pt": ('pt-BR-AntonioNeural', 600, 900, 14680064),
    "de": ('de-DE-ConradNeural', 600, 900, 14680064),
    "bn": ('bn-BD-PradeepNeural', 600, 900, 14680064),
    "vi": ('vi-VN-NamMinhNeural', 600, 900, 14680064),
    "fr": ('fr-FR-HenriNeural', 600, 900, 14680064),
    "ta": ('ta-IN-ValluvarNeural', 600, 900, 14680064),
    "ar": ("ar-SA-HamedNeural", 600, 900, 14 * 1024 * 1024),
    "th": ("th-TH-NiwatNeural", 600, 900, 14 * 1024 * 1024),
}


def token():
    url=os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]+"&"+urlencode({"audience":AUDIENCE})
    return common.request(Request(url,headers={"Authorization":"Bearer "+os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]}),20)["value"]


def retry_delay(error, attempt, now=None):
    """Respect Retry-After; defer rather than retry sooner than the server permits."""
    status = error.code if isinstance(error, HTTPError) else None
    delay = (45, 90, 180)[attempt] if status == 429 else (15, 30, 60)[attempt]
    header = error.headers.get("Retry-After") if isinstance(error, HTTPError) and error.headers else None
    if header:
        try:
            requested = float(header)
        except (ValueError, TypeError):
            try:
                timestamp = parsedate_to_datetime(header)
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                requested = (timestamp - (now or datetime.now(timezone.utc))).total_seconds()
            except (ValueError, TypeError, OverflowError):
                requested = 0
        if math.isfinite(requested):
            delay = max(delay, math.ceil(requested))
        elif requested > 0:
            return None
    return delay if delay <= 300 else None


def pending(language):
    for attempt in range(4):
        stage = "OIDC token"
        try:
            bearer = token()
            stage = "pending render"
            return common.request(Request(common.BASE+"/internal/longform-international/pending?"+urlencode({"language":language}),
                                  headers={"Authorization":"Bearer "+bearer}),120)
        except (HTTPError,URLError,TimeoutError) as ex:
            status = ex.code if isinstance(ex, HTTPError) else type(ex).__name__
            print(f"Private {stage} request attempt {attempt+1}/4: {status}", flush=True)
            if isinstance(ex,HTTPError) and ex.code not in (429,502,503,504):
                raise
            if attempt == 3:
                raise
            delay = retry_delay(ex, attempt)
            if delay is None:
                print("Server retry window exceeds five minutes; defer to a later scheduled run", flush=True)
                raise
            print(f"Waiting {delay}s before next private GET request", flush=True)
            time.sleep(delay)


def rate_string(rate):
    return f"{rate:+d}%"


class LocalizedSpeechError(RuntimeError):
    """A recoverable speech request exhausted its bounded retries."""


def split_failed_chunk(text):
    """Prefer sentence boundaries near the middle; never remove spoken words."""
    if len(text) < 90:
        return None
    lower, upper = len(text) // 3, len(text) * 2 // 3
    candidates = [
        m.end() for m in re.finditer(r"[.!?。！？।؟]\s*", text)
        if lower <= m.end() <= upper
    ]
    if not candidates:
        candidates = [m.start() for m in re.finditer(r"\s+", text)
                      if lower <= m.start() <= upper]
    if not candidates and layout.LANGUAGE == "th":
        offset = 0
        for piece in layout.tokens(text):
            offset += len(piece)
            if lower <= offset <= upper:
                candidates.append(offset)
    if not candidates:
        return None
    cut = min(candidates, key=lambda p: abs(p - len(text) / 2))
    left, right = text[:cut].strip(), text[cut:].strip()
    return (left, right) if left and right else None


async def speak_with_diagnostics(text, path, rate):
    """Retry localized speech; log only exception classes, never private prose."""
    import edge_tts
    async def receive():
        boundaries = []
        with path.open("wb") as f:
            async for event in edge_tts.Communicate(
                    text, common.VOICE, rate=rate, boundary="WordBoundary").stream():
                if event["type"] == "audio":
                    f.write(event["data"])
                elif event["type"] == "WordBoundary":
                    boundaries.append(event)
        return boundaries
    waits = (8, 20, 45)
    for attempt in range(4):
        try:
            boundaries = await asyncio.wait_for(receive(), 180)
            if path.stat().st_size < 1000 or not boundaries:
                raise ValueError("Empty audio or boundary metadata")
            return boundaries
        except Exception as error:
            print(f"Localized speech attempt {attempt + 1}/4 failed: {type(error).__name__}", flush=True)
            path.unlink(missing_ok=True)
            if attempt == 3:
                if type(error).__name__ in {"NoAudioReceived", "TimeoutError", "ValueError"}:
                    raise LocalizedSpeechError("Localized speech generation exhausted retries") from None
                raise RuntimeError("Localized speech generation failed") from None
            await asyncio.sleep(waits[attempt])


async def speech_parts(text, path, rate, depth=0):
    """Keep completed audio; recover a failed chunk with bounded smaller requests."""
    try:
        return [(text, path, await speak_with_diagnostics(text, path, rate))]
    except LocalizedSpeechError:
        halves = split_failed_chunk(text) if depth < 3 else None
        if not halves:
            raise
        print(f"Recovering failed speech chunk: {len(text)} chars, split depth {depth + 1}/3", flush=True)
        await asyncio.sleep(12)
        pieces = []
        for index, part in enumerate(halves):
            child = path.with_name(f"{path.stem}-s{index}{path.suffix}")
            pieces.extend(await speech_parts(part, child, rate, depth + 1))
        return pieces


def localized_chunks(text, limit=1300):
    if layout.LANGUAGE != "th":
        return common.chunks(text, limit)
    parts, current = [], ""
    for piece in layout.tokens(text):
        if len(piece) > limit:
            raise ValueError("Thai token exceeds speech limit")
        if current and len(current)+len(piece)>limit:
            parts.append(current.strip())
            current = ""
        current += piece
    if current.strip():
        parts.append(current.strip())
    if re.sub(r"\s+", "", "".join(parts)) != re.sub(r"\s+", "", text):
        raise ValueError("Thai speech chunk coverage")
    return parts


async def localized_narration(root, sections, rate):
    """Use exact returned word timings for each recovered part, not estimates."""
    import wave
    durations, chapter_wavs, chapter_cues, chapter_summaries = [], [], [], []
    for i, (title, body) in enumerate(sections):
        parts, cues, summaries, offset = [], [], [], 0.0
        _, paragraphs = common.section_plan(title, body)
        for j, (summary, prose) in enumerate(paragraphs):
            paragraph_start = offset
            for k, chunk in enumerate(localized_chunks(prose)):
                base = root / f"part-{i}-{j}-{k}.mp3"
                for spoken, mp3, boundaries in await speech_parts(chunk, base, rate):
                    wav = mp3.with_suffix(".wav")
                    common.ffmpeg("-i", mp3, "-ac", "1", "-ar", common.SAMPLE_RATE,
                                  "-c:a", "pcm_s16le", wav)
                    with wave.open(str(wav), "rb") as wf:
                        seconds = wf.getnframes() / wf.getframerate()
                    cues.extend((a + offset, b + offset, lines)
                                for a, b, lines in layout.caption_rows(spoken, boundaries, seconds))
                    offset += seconds + .35
                    mp3.unlink()
                    parts.append(wav)
            summaries.append((paragraph_start, offset, summary))
        path = root / f"chapter-{i}.wav"
        duration = common.merge_pcm(parts, path, .35)
        for part in parts:
            part.unlink()
        chapter_wavs.append(path)
        durations.append(duration)
        chapter_cues.append(cues)
        chapter_summaries.append(summaries)
        print(f"Narrated chapter {i+1}/{len(sections)}, {duration:.1f}s", flush=True)
    return durations, chapter_wavs, chapter_cues, chapter_summaries

async def make_narration(root, sections, language):
    voice, minimum, maximum, _=LANGS[language]
    common.VOICE=voice
    common.layout=layout
    if language == "hi":
        from longform_hindi_offline import narrate
        return narrate(root, sections)
    narrate = localized_narration if language in {"zh_TW","id","pt","de","bn","vi","fr","ta","ar","th"} else common.narration
    short=maximum <= 900
    rate=-5 if short else -12
    for attempt in range(3):
        durations,wavs,cues,summaries=await narrate(root,sections,rate_string(rate))
        total=sum(durations)+.7*(len(sections)-1)
        lower,upper=(700,875) if short else (1800,3600)
        if lower<=total<=upper or (attempt==2 and minimum<=total<=maximum-(2 if short else 0)):
            return durations,wavs,cues,total
        # Match speaking speed to measured audio. Never pad the video to meet
        # duration or truncate narration to fit the channel's limit.
        target=795 if short else (1950 if total<1800 else 3250)
        adjusted=round((100+rate)*total/target-100)
        adjusted=max(-30,min(32,adjusted))
        if adjusted==rate or attempt==2:
            raise ValueError("Narration duration outside language bounds")
        rate=adjusted
        print(f"Adjusting measured narration length ({total:.1f}s), rate {rate_string(rate)}",flush=True)
    raise ValueError("Narration failed")


async def render(root,item,language):
    layout.LANGUAGE=language
    voice, minimum, maximum, cap=LANGS[language]
    sections=common.split_script(item["script"])
    plans=[common.section_plan(t,b) for t,b in sections]
    use_photos = language == "hi" and item["episode"] == 5
    if use_photos:
        pictures = {key: common.photo(key) for key, _ in plans}
    elif any(key not in layout.CAPTIONS[language] for key,_ in plans):
        raise ValueError("Invalid licensed image plan")
    durations,wavs,captions,total=await make_narration(root,sections,language)
    # Mono speech, restrained static art and subtitle transitions. Preserve a
    # little headroom within the fixed shared private storage budget.
    budget=cap-512*1024
    audio_kbps=64 if budget*8/total>=105000 else 48
    maxrate=max(20,min(105,int((budget*8/total-audio_kbps*1000-5500)/1000)))
    fps=12
    for i,duration in enumerate(durations):
        if not captions[i] or captions[i][-1][1] < duration-2:
            raise ValueError("Incomplete subtitle timeline")
        ass=root/f"captions-{i}.ass"
        bg=root/f"backdrop-{i}.jpg"
        out=root/f"clip-{i}.mp4"
        key = plans[i][0]
        panel = common.photo_panel(pictures[key]) if use_photos else None
        layout.backdrop(bg, item, key, sections[i][0], panel=panel)
        layout.write_ass(ass,captions[i])
        extra=.7 if i<len(sections)-1 else 0
        common.ffmpeg("-loop","1","-framerate",str(fps),"-i",bg,"-vf",f"ass={ass}",
             "-t",f"{duration+extra:.6f}","-c:v","libx264","-threads","2","-preset","fast",
             "-tune","stillimage","-crf","28","-maxrate",f"{maxrate}k","-bufsize",f"{maxrate*8}k",
             "-g",str(fps*60),"-pix_fmt","yuv420p","-an",out)
        print(f"Rendered chapter {i+1}/{len(sections)}",flush=True)
    audio=root/"narration.wav"
    common.merge_pcm(wavs,audio,.7)
    concat=root/"concat.txt"
    concat.write_text("\n".join(f"file 'clip-{i}.mp4'" for i in range(len(sections)))+"\n",encoding="utf-8")
    final=root/"review.mp4"
    common.ffmpeg("-f","concat","-safe","0","-i",concat,"-i",audio,
           "-map","0:v:0","-map","1:a:0","-c:v","copy","-af","highpass=f=65,loudnorm=I=-16:TP=-2:LRA=9",
           "-c:a","aac","-b:a",f"{audio_kbps}k","-ac","1","-ar","44100","-shortest","-movflags","+faststart",final)
    common.ffmpeg("-xerror","-i",final,"-f","null","-")
    probe=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_format","-show_streams","-of","json",str(final)]))
    actual=float(probe["format"]["duration"])
    seconds=math.ceil(actual)
    streams=probe["streams"]
    if not (minimum<=actual<=maximum and minimum<=seconds<=maximum and len(streams)==2
            and any(s.get("codec_name")=="h264" and s.get("width")==1920 and s.get("height")==1080 for s in streams)
            and any(s.get("codec_name")=="aac" and s.get("channels")==1 for s in streams)
            and abs(actual-total)<2 and 12<final.stat().st_size<=cap):
        raise ValueError("Final video failed duration, format or size gate")
    scan=subprocess.run(["ffmpeg","-hide_banner","-nostdin","-i",str(final),"-map","0:a:0",
        "-af","silencedetect=noise=-45dB:d=3","-f","null","-"],capture_output=True,text=True,timeout=300,check=True)
    silences=[float(v) for v in re.findall(r"silence_duration:\s*([0-9.]+)",scan.stderr)]
    if silences and max(silences)>4.0:
        raise ValueError("Unexpected long silence")
    offset=0; chapters=[]
    for (title,_),duration in zip(sections,durations):
        n=math.floor(offset);chapters.append(f"{n//60:02}:{n%60:02} {title}");offset+=duration+.7
    video=final.read_bytes()
    m={"language":language,"episode":item["episode"],"revision":item["revision"],"duration_seconds":seconds,
       "voice":voice,"sha256":hashlib.sha256(video).hexdigest(),"script_sha256":item["script_sha256"],
       "chapters":"\n".join(chapters),"decode_check":"pass"}
    print(f"Full MP4 decode, format, silence and size gates passed: {seconds}s, {len(video)} bytes",flush=True)
    result=common.request(Request(common.BASE+"/internal/longform-international/prepare?"+urlencode({"language":language}),
       data=json.dumps(m,ensure_ascii=False).encode("utf-8")+b"\n"+video,
       headers={"Authorization":"Bearer "+token(),"Content-Type":"application/octet-stream"},method="POST"),240)
    if (result.get("status")!="review_ready" or result.get("language")!=language
            or result.get("episode")!=item["episode"] or result.get("revision")!=item["revision"]):
        raise ValueError("Private save not confirmed")
    print(f"Private video saved: {language}, episode {item['episode']}, {seconds}s",flush=True)


def main():
    if len(sys.argv)!=2 or sys.argv[1] not in LANGS:
        raise ValueError("Unsupported language")
    language=sys.argv[1]
    item=pending(language)
    if item.get("status")=="storage_limit":
        print("Private storage capacity gate: deferred until space is available")
        return
    if item.get("status")=="no_pending":
        print("No pending localized episode")
        return
    if (item.get("status")!="render_pending" or item.get("language")!=language or not 1 <= item.get("episode",0) <= 100000
            or hashlib.sha256(item["script"].encode("utf-8")).hexdigest()!=item["script_sha256"]):
        raise ValueError("Invalid render request")
    with tempfile.TemporaryDirectory(prefix="private-international-") as temp:
        asyncio.run(render(Path(temp),item,language))


if __name__=="__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"Private render request failed: HTTP {error.code}") from None
    except Exception as error:
        # No private prose, video, keys or server response bodies in public logs.
        raise SystemExit(f"Private render failed: {type(error).__name__}") from None
