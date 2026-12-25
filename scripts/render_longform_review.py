"""Render the oldest private pending longform episode. No public artifact or upload."""
import asyncio
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
import wave

BASE = "https://tak-auto-trend-factory.onrender.com"
VOICE = "ko-KR-InJoonNeural"
RATE = "-12%"
SAMPLE_RATE = 24000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(req, timeout=90):
    with build_opener(NoRedirect()).open(req, timeout=timeout) as response:
        return json.load(response)


def token():
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&" + urlencode({"audience": "tak-auto-longform-review"})
    return request(Request(url, headers={"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]}), 20)["value"]


def pending():
    for attempt in range(3):
        try:
            return request(Request(BASE + "/internal/longform/pending", headers={"Authorization": "Bearer " + token()}))
        except (HTTPError, URLError, TimeoutError) as e:
            if isinstance(e, HTTPError) and e.code not in {429, 502, 503, 504}:
                raise
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def split_script(script):
    sections = []
    for line in script.splitlines():
        if line.startswith("## "):
            sections.append([line[3:].strip(), []])
        elif sections:
            sections[-1][1].append(line)
        elif line.strip() and not line.startswith("# "):
            raise ValueError("Unassigned narration before the first heading")
    result = [(title, "\n".join(body).strip()) for title, body in sections]
    if not 2 <= len(result) <= 30 or any(not t or not b for t, b in result):
        raise ValueError("Unexpected chapter structure")
    return result


def chunks(body, limit=1300):
    # Preserve all prose, including paragraphs that exceed our request limit.
    blocks = []
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        while len(para) > limit:
            cut = max(para.rfind(". ", 0, limit), para.rfind(" ", 0, limit))
            cut = cut + 1 if cut > limit // 2 else limit
            blocks.append(para[:cut].strip())
            para = para[cut:].strip()
        if para:
            blocks.append(para)
    output = []
    for block in blocks:
        if output and len(output[-1]) + len(block) + 2 <= limit:
            output[-1] += "\n\n" + block
        else:
            output.append(block)
    return output


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", *map(str, args)],
                   check=True, capture_output=True, timeout=600)


def card(path, headline, episode, index):
    from PIL import Image, ImageDraw, ImageFont
    font_path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    bold_path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
    im = Image.new("RGB", (1920, 1080), (22, 42, 48))
    d = ImageDraw.Draw(im)
    gold, ivory = (222, 179, 101), (247, 240, 224)
    d.text((120, 120), "인생의 후반전  |  삶의 지혜", font=ImageFont.truetype(font_path, 42), fill=gold)
    d.line((120, 228, 1800, 228), fill=(90, 110, 109), width=2)
    d.line((120, 900, 1800, 900), fill=(90, 110, 109), width=2)
    text = headline.strip()
    f = ImageFont.truetype(bold_path, 78)
    lines, line = [], ""
    for char in text:
        if d.textlength(line + char, font=f) > 1500:
            lines.append(line.strip()); line = ""
        line += char
    if line: lines.append(line.strip())
    if len(lines) > 5:
        raise ValueError("Chapter heading too long")
    d.multiline_text((960, 540), "\n".join(lines), font=f, fill=ivory, anchor="mm", align="center", spacing=24)
    im.save(path)


def caption_rows(text, boundaries, duration):
    """Group speech metadata into readable caption phrases, keeping original spacing."""
    from PIL import ImageFont
    source = re.sub(r"\s+", " ", text).strip()
    font_path = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc"
    if os.name == "nt":
        font_path = "C:/Windows/Fonts/NotoSerifKR-VF.ttf"
    font = ImageFont.truetype(font_path, 72, index=0 if os.name == "nt" else 1)
    words = []
    cursor = 0
    for event in boundaries:
        word = event["text"].strip()
        if not word:
            continue
        start = event["offset"] / 10_000_000
        end = min(duration, (event["offset"] + event["duration"]) / 10_000_000)
        if start >= duration or end <= start:
            continue
        pos = source.find(word, cursor)
        if pos == -1 or pos - cursor > 12:
            # Korean number readings or tokenizer variants may differ from source.
            piece = " " + word
        else:
            prefix = source[cursor:pos]
            # Punctuation between words belongs to the previous spoken phrase.
            trailing = re.match(r"^[,.;:!?。！？…]+", prefix)
            if trailing and words:
                old_start, old_end, old_piece = words[-1]
                words[-1] = (old_start, old_end, old_piece + trailing.group(0))
                prefix = prefix[len(trailing.group(0)):]
            piece = prefix + word
            cursor = pos + len(word)
        words.append((start, end, piece))
    if not words:
        raise ValueError("No speech boundaries for captions")
    if cursor and len(source) - cursor <= 10:
        a,b,last = words[-1]; words[-1] = (a,b,last + source[cursor:])

    def wrap(s):
        out, line = [], ""
        for word in s.strip().split():
            joined = (line + " " + word).strip()
            if line and font.getlength(joined) > 1000:
                out.append(line); line = word
            else:
                line = joined
        if line:
            out.append(line)
        return out

    groups = []
    phrase = ""; start = end = 0.0
    for a,b,piece in words:
        candidate = phrase + piece
        if phrase and (len(wrap(candidate)) > 2 or b-start > 5.5 or (re.search(r"[.!?。！？]\s*$", phrase) and end-start > 1.0)):
            groups.append((start,end,wrap(phrase)))
            phrase = ""
        if not phrase:
            start = a
        phrase += piece; end = b
    if phrase:
        groups.append((start,end,wrap(phrase)))
    result = []
    for i,(a,b,lines) in enumerate(groups):
        stop = min(duration, groups[i+1][0] if i+1 < len(groups) else b+.28)
        if stop > a and lines:
            result.append((a,stop,lines))
    if not result:
        raise ValueError("No caption groups")
    return result


def ass_time(seconds):
    cs = max(0, round(seconds*100))
    return f"{cs//360000}:{cs//6000%60:02}:{cs//100%60:02}.{cs%100:02}"


def write_ass(path, cues):
    # A different original layout, using a readable serif and real archival picture.
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Narration,Noto Serif CJK KR,72,&H00EBF9FF,&H00EBF9FF,&H00131517,&H00131517,-1,0,0,0,100,100,0,0,1,1,0,4,95,840,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for a,b,phrase in cues:
        # Prevent source punctuation from becoming ASS markup.
        safe = r"\N".join(s.replace("\\", "").replace("{", "(").replace("}", ")") for s in phrase)
        lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(b)},Narration,,0,0,0,,{{\\an4\\pos(95,520)}}{safe}")
    path.write_text(header+"\n".join(lines)+"\n",encoding="utf-8")


def backdrop(path, item):
    from PIL import Image, ImageDraw, ImageFont
    if "쇼펜하우어" in item["script"]:
        # Johann Schäfer, 1859; Artistosteles, CC0 colorization (2019).
        # https://commons.wikimedia.org/wiki/File:Arthur_Schopenhauer_colorized.png
        asset = Path(__file__).parent / "assets" / "schopenhauer_backdrop.b64"
        path.write_bytes(base64.b64decode(asset.read_text(encoding="ascii"), validate=True))
    else:
        # Other topics do not borrow an unrelated philosopher's likeness.
        im = Image.new("RGB", (1920,1080), "#151312")
        d = ImageDraw.Draw(im)
        font = ImageFont.truetype("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",39,index=1)
        d.text((90,73),"인생의 후반전",font=font,fill="#e0c79c")
        d.line((90,148,320,148),fill="#b4905b",width=3)
        im.save(path, quality=90)


async def speak(text, path, rate):
    import edge_tts
    async def receive():
        boundaries = []
        with path.open("wb") as f:
            async for event in edge_tts.Communicate(text, VOICE, rate=rate, boundary="WordBoundary").stream():
                if event["type"] == "audio":
                    f.write(event["data"])
                elif event["type"] == "WordBoundary":
                    boundaries.append(event)
        return boundaries
    for i in range(3):
        try:
            boundaries = await asyncio.wait_for(receive(), 180)
            if path.stat().st_size < 1000 or not boundaries:
                raise ValueError("Empty speech or caption timings")
            return boundaries
        except Exception:
            path.unlink(missing_ok=True)
            if i == 2:
                raise RuntimeError("Speech generation failed") from None
            await asyncio.sleep(3 * (i + 1))


def merge_pcm(files, output, pause):
    count = 0
    with wave.open(str(output), "wb") as out:
        out.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for i, path in enumerate(files):
            with wave.open(str(path), "rb") as part:
                if (part.getnchannels(), part.getsampwidth(), part.getframerate()) != (1, 2, SAMPLE_RATE):
                    raise ValueError("Bad PCM")
                n = part.getnframes()
                out.writeframes(part.readframes(n)); count += n
            if i != len(files) - 1:
                n = round(pause * SAMPLE_RATE)
                out.writeframes(b"\x00\x00" * n); count += n
    return count / SAMPLE_RATE


async def narration(root, sections, rate):
    durations, chapter_wavs, chapter_cues = [], [], []
    for i, (_, body) in enumerate(sections):
        parts, cues, offset = [], [], 0.0
        for j, chunk in enumerate(chunks(body)):
            mp3, wav = root / f"part-{i}-{j}.mp3", root / f"part-{i}-{j}.wav"
            boundaries = await speak(chunk, mp3, rate)
            ffmpeg("-i", mp3, "-ac", "1", "-ar", SAMPLE_RATE, "-c:a", "pcm_s16le", wav)
            with wave.open(str(wav),"rb") as wf:
                seconds = wf.getnframes()/wf.getframerate()
            cues.extend((a+offset,b+offset,lines) for a,b,lines in caption_rows(chunk,boundaries,seconds))
            offset += seconds + .35
            mp3.unlink(); parts.append(wav)
        path = root / f"chapter-{i}.wav"
        duration = merge_pcm(parts, path, .35)
        for p in parts: p.unlink()
        chapter_wavs.append(path); durations.append(duration); chapter_cues.append(cues)
        print(f"Narrated chapter {i+1}/{len(sections)}, {duration:.1f}s", flush=True)
    return durations, chapter_wavs, chapter_cues


async def render(root, item):
    sections = split_script(item["script"])
    rate = RATE
    durations, wavs, captions = await narration(root, sections, rate)
    if sum(durations) + .7 * (len(sections) - 1) < 1800:
        rate = "-22%"
        print("Adjusting narration rate for requested minimum duration", flush=True)
        durations, wavs, captions = await narration(root, sections, rate)
    total = sum(durations) + .7 * (len(sections) - 1)
    if not 1800 <= total <= 3600:
        raise ValueError(f"Narration duration outside target: {total:.1f}s")
    bg = root / "backdrop.jpg"
    backdrop(bg,item)
    for i, duration in enumerate(durations):
        ass, mp4 = root / f"captions-{i}.ass", root / f"clip-{i}.mp4"
        write_ass(ass,captions[i])
        extra = .7 if i < len(sections) - 1 else 0
        ffmpeg("-loop", "1", "-framerate", "12", "-i", bg, "-vf", f"ass={ass}", "-t", f"{duration+extra:.6f}", "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-tune", "stillimage", "-crf", "29", "-g", "120", "-pix_fmt", "yuv420p", "-an", mp4)
        print(f"Rendered chapter visual {i+1}/{len(sections)}", flush=True)
    audio = root / "narration.wav"; merge_pcm(wavs, audio, .7)
    concat = root / "concat.txt"
    concat.write_text("\n".join(f"file 'clip-{i}.mp4'" for i in range(len(sections))) + "\n", encoding="utf-8")
    final = root / "review.mp4"
    ffmpeg("-f", "concat", "-safe", "0", "-i", concat, "-i", audio, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-af", "highpass=f=65,loudnorm=I=-16:TP=-2:LRA=9", "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", "44100", "-shortest", "-movflags", "+faststart", final)
    ffmpeg("-xerror", "-i", final, "-f", "null", "-")
    probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(final)]))
    seconds = round(float(probe["format"]["duration"]))
    streams = probe["streams"]
    if not (1800 <= seconds <= 3600 and len(streams) == 2 and any(s.get("width") == 1920 and s.get("height") == 1080 for s in streams) and any(s.get("codec_type") == "audio" for s in streams)):
        raise ValueError("Invalid final media")
    if final.stat().st_size > 48 * 1024 * 1024:
        raise ValueError("Video exceeds private storage limit")
    offset = 0; chapters = []
    for (title, _), duration in zip(sections, durations):
        n = math.floor(offset); chapters.append(f"{n//60:02}:{n%60:02} {title}"); offset += duration + .7
    video = final.read_bytes()
    meta = {"episode": item["episode"], "revision": item["revision"], "script_sha256": item["script_sha256"], "duration_seconds": seconds,
            "sha256": hashlib.sha256(video).hexdigest(), "chapters": "\n".join(chapters), "voice": VOICE, "decode_check": "pass"}
    print(f"Validated full MP4: {seconds}s, {len(video)} bytes. Uploading privately.", flush=True)
    result = request(Request(BASE+"/internal/longform/prepare", data=json.dumps(meta, ensure_ascii=False).encode()+b"\n"+video,
                             headers={"Authorization": "Bearer "+token(), "Content-Type": "application/octet-stream"}, method="POST"), 180)
    if result.get("status") != "review_ready" or result.get("episode") != item["episode"]:
        raise ValueError("Private registration not confirmed")
    print(f"Review ready: episode {item['episode']}, revision {item['revision']}, {seconds}s", flush=True)


def main():
    item = pending()
    if item.get("status") == "no_pending":
        print("No pending episode."); return
    if item.get("status") != "render_pending" or hashlib.sha256(item["script"].encode()).hexdigest() != item["script_sha256"]:
        raise ValueError("Unexpected pending response")
    with tempfile.TemporaryDirectory(prefix="private-longform-") as temp:
        asyncio.run(render(Path(temp), item))


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        raise SystemExit(f"Private render request failed: HTTP {error.code}") from None
    except Exception as error:
        # Public workflow logs must never include private content or HTTP bodies.
        raise SystemExit(f"Private render failed: {type(error).__name__}") from None
