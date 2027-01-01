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

try:
    from . import longform_layout_r5 as layout
except ImportError:
    import longform_layout_r5 as layout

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


def section_plan(title, body):
    """Private editorial markers are displayed, never synthesized."""
    image_key = None
    paragraphs = []
    for block in re.split(r"\n\s*\n", body.strip()):
        image = re.fullmatch(r"<!-- image: ([a-z_]+) -->", block.strip())
        if image:
            if image_key is not None:
                raise ValueError("Duplicate chapter image")
            image_key = image.group(1)
            continue
        match = re.match(r"<!-- summary: ([^\n]+?) -->\s*\n", block)
        summary = match.group(1) if match else title
        prose = block[match.end():].strip() if match else block.strip()
        if not prose or "<!--" in prose:
            raise ValueError("Invalid editorial annotation")
        paragraphs.append((summary, prose))
    if not paragraphs:
        raise ValueError("No paragraphs")
    return image_key, paragraphs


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
    font = ImageFont.truetype(font_path, 58, index=0 if os.name == "nt" else 1)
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

    def wrap(tokens):
        result, line, lines = [], "", 1
        for a,b,piece in tokens:
            piece = re.sub(r"\s+", " ", piece)
            if not line:
                piece = piece.lstrip()
            if line and font.getlength(line + piece) > 980:
                lines += 1
                line = piece.lstrip()
                result.append((a,b,line,True))
            else:
                line += piece
                result.append((a,b,piece,False))
        return lines, result

    groups = []
    page = []
    for word in words:
        trial = page + [word]
        lines, _ = wrap(trial)
        if page and (lines > 4 or word[1]-page[0][0] > 15):
            groups.append(page)
            page = [word]
        else:
            page = trial
    if page:
        groups.append(page)
    result = []
    for i,group in enumerate(groups):
        start = group[0][0]
        stop = min(duration, groups[i+1][0][0] if i+1 < len(groups) else duration)
        _, wrapped = wrap(group)
        if stop <= start:
            continue
        # All forthcoming words remain ivory; spoken words turn gold in place.
        # No animation or scrolling apart from the synchronized word colour.
        pieces = []
        for j,(a,b,piece,newline) in enumerate(wrapped):
            next_start = wrapped[j+1][0] if j+1 < len(wrapped) else stop
            centiseconds = max(1,round((next_start-start)*100)-round((a-start)*100))
            prefix = r"\N" if newline else ""
            pieces.append(prefix + "{\\k%d}" % centiseconds + ass_safe(piece))
        result.append((start,stop,"".join(pieces)))
    if not result:
        raise ValueError("No caption groups")
    return result


def ass_time(seconds):
    cs = max(0, round(seconds*100))
    return f"{cs//360000}:{cs//6000%60:02}:{cs//100%60:02}.{cs%100:02}"


def ass_safe(s):
    return s.replace("\\", "").replace("{", "(").replace("}", ")")


def write_ass(path, cues, summaries):
    # A different original layout, using a readable serif and real archival picture.
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Narration,Noto Serif CJK KR,58,&H0061D2FF,&H00EBF9FF,&H00131517,&H00131517,-1,0,0,0,100,100,0,0,1,1,0,4,95,840,0,1
Style: Summary,Noto Sans CJK KR,40,&H00B1D5F3,&H00B1D5F3,&H00131517,&H00131517,-1,0,0,0,100,100,0,0,1,1,0,7,95,840,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for a,b,phrase in cues:
        lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(b)},Narration,,0,0,0,,{{\\an4\\pos(95,590)}}{phrase}")
    from PIL import ImageFont
    p = "C:/Windows/Fonts/NotoSansKR-VF.ttf" if os.name == "nt" else "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
    font = ImageFont.truetype(p, 40, index=0 if os.name=="nt" else 1)
    for a,b,summary in summaries:
        wrapped, line = [], ""
        for word in summary.split():
            trial = (line+" "+word).strip()
            if line and font.getlength(trial)>980:
                wrapped.append(line); line=word
            else: line=trial
        if line: wrapped.append(line)
        if len(wrapped)>2:
            raise ValueError("Paragraph summary too long")
        safe = r"\N".join(ass_safe(s) for s in wrapped)
        lines.append(f"Dialogue: 1,{ass_time(a)},{ass_time(b)},Summary,,0,0,0,,{{\\an7\\pos(95,205)}}{safe}")
    path.write_text(header+"\n".join(lines)+"\n",encoding="utf-8")


def backdrop(path, item, key=None):
    from PIL import Image, ImageDraw, ImageFont
    if key and key != "schopenhauer":
        assets = json.loads((Path(__file__).parent / "assets" / "topic_backdrops.json").read_text(encoding="ascii"))
        if key not in assets:
            raise ValueError("Unknown licensed chapter image")
        path.write_bytes(base64.b64decode(assets[key],validate=True))
    elif key == "schopenhauer" or "쇼펜하우어" in item["script"]:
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


async def narration(root, sections, rate, *, timed_opening=False):
    durations, chapter_wavs, chapter_cues, chapter_summaries = [], [], [], []
    for i, (title, body) in enumerate(sections):
        parts, cues, summaries, offset = [], [], [], 0.0
        _, paragraphs = section_plan(title,body)
        for j, (summary, prose) in enumerate(paragraphs):
            paragraph_start = offset
            for k, chunk in enumerate(chunks(prose)):
                mp3, wav = root / f"part-{i}-{j}-{k}.mp3", root / f"part-{i}-{j}-{k}.wav"
                boundaries = await speak(chunk, mp3, rate)
                ffmpeg("-i", mp3, "-ac", "1", "-ar", SAMPLE_RATE, "-c:a", "pcm_s16le", wav)
                with wave.open(str(wav),"rb") as wf:
                    seconds = wf.getnframes()/wf.getframerate()
                if timed_opening and i == 0 and j < 4:
                    # Fit the four approved beats, including the pause between blocks.
                    target = (6, 9, 8, 7)[j] - .35
                    factor = seconds / target
                    if not .65 <= factor <= 1.5:
                        raise ValueError("Opening pacing outside natural range")
                    fitted = wav.with_suffix(".fit.wav")
                    ffmpeg("-i", wav, "-af", f"atempo={factor:.6f},apad,atrim=duration={target}",
                           "-ar", SAMPLE_RATE, "-ac", "1", fitted)
                    fitted.replace(wav)
                    boundaries = [{**b, "offset": round(b["offset"] / factor)} for b in boundaries]
                    seconds = target
                cues.extend((a+offset,b+offset,lines) for a,b,lines in layout.caption_rows(chunk,boundaries,seconds))
                offset += seconds + .35
                mp3.unlink(); parts.append(wav)
            summaries.append((paragraph_start,offset,summary))
        path = root / f"chapter-{i}.wav"
        duration = merge_pcm(parts, path, .35)
        for p in parts: p.unlink()
        chapter_wavs.append(path); durations.append(duration); chapter_cues.append(cues)
        chapter_summaries.append(summaries)
        print(f"Narrated chapter {i+1}/{len(sections)}, {duration:.1f}s", flush=True)
    return durations, chapter_wavs, chapter_cues, chapter_summaries


def photo(key):
    from io import BytesIO
    from PIL import Image
    # Fixed Pexels sources, never a remote address provided by a script.
    photos = {"reading": (21915395, "cmrcn"), "walking": (26529703, "bayram-yalcin-86843184"),
              "garden": (7728123, "greta-hoffman")}
    number, author = photos[key]
    url = f"https://images.pexels.com/photos/{number}/pexels-photo-{number}.jpeg?cs=srgb&dl=pexels-{author}-{number}.jpg&fm=jpg"
    print(f"Loading Pexels photo {number}", flush=True)
    with build_opener(NoRedirect()).open(Request(url), timeout=40) as response:
        raw = response.read(24*1024*1024 + 1)
    if len(raw) > 24*1024*1024:
        raise ValueError("Photo exceeds size limit")
    with Image.open(BytesIO(raw)) as image:
        image.thumbnail((1500, 1500))
        return image.convert("RGB")


def create_cover(item, key, picture=None):
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont
    lines = item.get("cover_lines") or [item["title"]]
    if len(lines) != 3 or any(not isinstance(line, str) or not 1 <= len(line) <= 14 for line in lines):
        raise ValueError("Three short cover lines required")
    image = Image.new("RGB", (1280, 720), "#162e2d")
    if picture is not None:
        from PIL import ImageOps
        image.paste(ImageOps.fit(picture, (640, 720), centering=(.5, .4)), (640, 0))
    else:
        assets = json.loads((Path(__file__).parent / "assets" / "topic_backdrops_r5.json").read_text(encoding="ascii"))
        art = Image.open(BytesIO(base64.b64decode(assets[key]))).convert("RGB")
        image.paste(art.crop((1110, 270, 1825, 845)).resize((640, 515)), (640, 100))
    draw = ImageDraw.Draw(image)
    font_path = "C:/Windows/Fonts/NotoSansKR-VF.ttf" if os.name=="nt" else "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
    def cover_font(size):
        font = ImageFont.truetype(font_path, size, index=0 if os.name=="nt" else 1)
        if os.name=="nt":
            font.set_variation_by_name("Bold")
        return font
    draw.text((54, 65), f"인생의 후반전  ·  제{item['episode']}화",
              font=cover_font(36), fill="#E6D7B1")
    draw.rectangle((54, 154, 200, 160), fill="#F6C55E")
    for i, line in enumerate(lines):
        size = 114 if i == 0 else 108
        font = cover_font(size)
        while draw.textlength(line, font=font) > 570:
            size -= 2
            font = cover_font(size)
        highlight = i > 0 if picture is not None else i == 2
        draw.text((48, 178 + 138 * i), line, font=font, fill="#FFD15F" if highlight else "#FFF9E8")
    out = BytesIO()
    image.save(out, format="JPEG", quality=92, optimize=True)
    return base64.b64encode(out.getvalue()).decode("ascii")


async def render(root, item):
    sections = split_script(item["script"])
    keys = [section_plan(*section)[0] for section in sections]
    short = item["episode"] >= 5 and item.get("format") == "short"
    pictures = {key: photo(key) for key in set(keys)} if short else {}
    cover = create_cover(item, keys[0], pictures.get(keys[0])) if item["episode"] >= 4 else None
    minimum, maximum = (600, 900) if short else (1800, 3600)
    rate = RATE
    for attempt in range(3):
        durations, wavs, captions, summaries = await narration(root, sections, rate, timed_opening=short)
        total = sum(durations) + .7 * (len(sections) - 1)
        print(f"Measured narration: {total:.1f}s at {rate}", flush=True)
        if not short and total < minimum and attempt == 0:
            rate = "-22%"
            continue
        if not short or 720 <= total <= 840:
            break
        adjusted = round((100 + int(rate[:-1])) * (total - 30) / 750 - 100)
        adjusted = f"{max(-30, min(20, adjusted)):+d}%"
        if adjusted == rate:
            break
        rate = adjusted
    if not minimum <= total <= maximum or short and not 720 <= total <= 840:
        raise ValueError(f"Narration duration outside target: {total:.1f}s")
    # Retain normal quality; the owner authorized older-revision cleanup.
    # The server separately enforces per-video and total storage limits.
    budget = 46*1024*1024
    audio_kbps = 64
    maxrate = max(24,min(105,int((budget*8/total-audio_kbps*1000-4500)/1000)))
    fps = 12
    for i, duration in enumerate(durations):
        ass, mp4 = root / f"captions-{i}.ass", root / f"clip-{i}.mp4"
        bg = root / f"backdrop-{i}.jpg"
        if short:
            from PIL import Image, ImageOps
            panel = Image.new("RGB", (1920, 1080), "#0d1b1d")
            panel.paste(ImageOps.fit(pictures[keys[i]], (720, 630)), (1130, 240))
            panel.save(bg, quality=90)
        else:
            layout.backdrop(bg,item,keys[i])
        extra = .7 if i < len(sections) - 1 else 0
        layout.write_ass(ass,captions[i],layout.display_title(item),sections[i][0],item["episode"],duration+extra)
        ffmpeg("-loop", "1", "-framerate", str(fps), "-i", bg, "-vf", f"ass={ass}", "-t", f"{duration+extra:.6f}", "-c:v", "libx264", "-threads", "2", "-preset", "fast", "-tune", "stillimage", "-crf", "28", "-maxrate", f"{maxrate}k", "-bufsize", f"{maxrate*8}k", "-g", str(fps*60), "-pix_fmt", "yuv420p", "-an", mp4)
        print(f"Rendered chapter visual {i+1}/{len(sections)}", flush=True)
    audio = root / "narration.wav"; merge_pcm(wavs, audio, .7)
    concat = root / "concat.txt"
    concat.write_text("\n".join(f"file 'clip-{i}.mp4'" for i in range(len(sections))) + "\n", encoding="utf-8")
    final = root / "review.mp4"
    ffmpeg("-f", "concat", "-safe", "0", "-i", concat, "-i", audio, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-af", "highpass=f=65,loudnorm=I=-16:TP=-2:LRA=9", "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "1", "-ar", "44100", "-shortest", "-movflags", "+faststart", final)
    ffmpeg("-xerror", "-i", final, "-f", "null", "-")
    probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(final)]))
    seconds = round(float(probe["format"]["duration"]))
    streams = probe["streams"]
    if not (minimum <= seconds <= maximum and len(streams) == 2 and any(s.get("width") == 1920 and s.get("height") == 1080 for s in streams) and any(s.get("codec_type") == "audio" for s in streams)):
        raise ValueError("Invalid final media")
    if final.stat().st_size > budget:
        raise ValueError("Video exceeds private storage limit")
    offset = 0; chapters = []
    for (title, _), duration in zip(sections, durations):
        n = math.floor(offset); chapters.append(f"{n//60:02}:{n%60:02} {title}"); offset += duration + .7
    video = final.read_bytes()
    meta = {"episode": item["episode"], "revision": item["revision"], "script_sha256": item["script_sha256"], "duration_seconds": seconds,
            "sha256": hashlib.sha256(video).hexdigest(), "chapters": "\n".join(chapters), "voice": VOICE, "decode_check": "pass"}
    if cover:
        meta["cover_b64"] = cover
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
    print("Private review source verified", flush=True)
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
