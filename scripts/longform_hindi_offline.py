"""Offline Hindi speech with measured sentence timing; private runner only.

Kokoro-82M v1.0 weights: Apache-2.0, https://huggingface.co/hexgrad/Kokoro-82M
ONNX wrapper and pinned model files: https://github.com/thewh1teagle/kokoro-onnx
No remote inference, no private prose or media saved to public artifacts.
"""
import contextlib
import io
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import wave

import numpy as np

import render_longform_review as common
import longform_international_layout as layout

VOICE = "hm_omega"
RATE = 24000
PAUSE = .16


def _seconds(path):
    with wave.open(str(path), "rb") as f:
        if (f.getnchannels(), f.getsampwidth(), f.getframerate()) != (1, 2, RATE):
            raise ValueError("Invalid Hindi PCM")
        return f.getnframes() / RATE


def _voice_model():
    from kokoro_onnx import Kokoro
    os.environ["ONNX_PROVIDER"] = "CPUExecutionProvider"
    # Avoid library logs containing source text or phonemes.
    logging.disable(logging.CRITICAL)
    from pathlib import Path
    model = Path(os.environ["HINDI_KOKORO_MODEL"])
    voices = Path(os.environ["HINDI_KOKORO_VOICES"])
    return Kokoro(str(model), str(voices))


def _speak(model, phrase, path):
    # Local CPU inference, not an external speech service.
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        samples, rate = model.create(phrase, voice=VOICE, speed=1.0, lang="hi")
    samples = np.asarray(samples, dtype=np.float32).reshape(-1)
    secs = len(samples) / float(rate)
    if rate != RATE or not .20 <= secs <= 50 or not np.isfinite(samples).all():
        raise ValueError("Invalid speech sample")
    rms = float(np.sqrt(np.mean(samples * samples)))
    if not .002 < rms < .8 or float(np.max(np.abs(samples))) < .01:
        raise ValueError("Silent or invalid Hindi speech sample")
    pcm = (np.clip(samples, -.99, .99) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        w.writeframes(pcm.tobytes())
    return _seconds(path)


def _karaoke(units, begins, stop, font):
    # Each highlighted sentence or clause begins at the actual start of
    # its separately synthesized audio, not a guessed word timestamp.
    groups = []
    page = []
    for i, unit in enumerate(units):
        if page and layout.wrap([units[x] for x in page] + [unit], font)[0] > layout.LINES:
            groups.append(page)
            page = []
        page.append(i)
    if page:
        groups.append(page)
    out = []
    for j, indices in enumerate(groups):
        a = begins[indices[0]]
        b = begins[groups[j+1][0]] if j+1 < len(groups) else stop
        if b <= a:
            raise ValueError("Invalid Hindi subtitle timing")
        parts = []
        for i, first, sep, piece in layout.wrap([units[x] for x in indices], font)[1]:
            k = indices[i]
            end = begins[indices[i+1]] if i+1 < len(indices) else b
            tag = "{\\k%d}" % max(1, round((end-a)*100)-round((begins[k]-a)*100)) if first else ""
            parts.append(sep + tag + layout.safe(piece))
        out.append((a, b, "".join(parts)))
    return out


def _chapter(model, root, section, i, font):
    _, paragraphs = common.section_plan(*section)
    chapter = root / f"hindi-chapter-{i}.wav"
    cues, count = [], 0
    pause = round(RATE * PAUSE)
    with wave.open(str(chapter), "wb") as w:
        w.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        for j, (_, prose) in enumerate(paragraphs):
            source = re.sub(r"\s+", " ", prose).strip()
            units = layout.sentence_units(source, font)
            if not units:
                raise ValueError("Empty Hindi paragraph")
            begins = []
            for k, unit in enumerate(units):
                if count:
                    w.writeframes(b"\0\0"*pause)
                    count += pause
                begins.append(count/RATE)
                part = root / f"hindi-part-{i}-{j}-{k}.wav"
                _speak(model, unit[2], part)
                with wave.open(str(part), "rb") as p:
                    frames = p.getnframes()
                    w.writeframes(p.readframes(frames))
                    count += frames
                part.unlink()
            cues.extend(_karaoke(units, begins, count/RATE, font))
    duration = _seconds(chapter)
    if not cues or abs(cues[-1][1] - duration) > .1:
        raise ValueError("Incomplete Hindi chapter timeline")
    return duration, chapter, cues


def _probe(path, seconds):
    if not 45 <= seconds <= 165:
        raise ValueError("Hindi sample must be roughly one to two minutes")
    scan = subprocess.run(["ffmpeg","-hide_banner","-nostdin","-i",str(path),
        "-af","silencedetect=noise=-45dB:d=3","-f","null","-"],
        capture_output=True,text=True,timeout=120,check=True)
    silences = [float(v) for v in re.findall(r"silence_duration:\s*([0-9.]+)", scan.stderr)]
    if silences and max(silences) > 4:
        raise ValueError("Hindi probe contains unexpected silence")
    print(f"Hindi local voice probe passed: {seconds:.1f}s, valid PCM and silence gate", flush=True)


def narrate(root, sections):
    model = _voice_model()
    font = layout.font(layout.BODY_SIZE)
    durations, wavs, captions = [], [], []
    for i, section in enumerate(sections):
        duration, path, cues = _chapter(model, root, section, i, font)
        if i == 0:
            _probe(path, duration)
        durations.append(duration)
        wavs.append(path)
        captions.append(cues)
        print(f"Narrated Hindi chapter {i+1}/{len(sections)}, {duration:.1f}s", flush=True)
    gaps = .7 * (len(sections)-1)
    total = sum(durations)+gaps
    if not 700 <= total <= 875:
        factor = sum(durations)/(795-gaps)
        if not .85 <= factor <= 1.30:
            raise ValueError("Hindi natural tempo outside safe range")
        print(f"Adjusting Hindi measured audio tempo: {factor:.3f}", flush=True)
        for i, path in enumerate(wavs):
            changed = root / f"hindi-tempo-{i}.wav"
            common.ffmpeg("-i",path,"-af",f"atempo={factor:.6f}",
                           "-c:a","pcm_s16le","-ac","1","-ar",RATE,changed)
            actual = _seconds(changed)
            # Scale each actual sentence interval using the measured result.
            ratio = actual/durations[i]
            def scale_tags(text):
                return re.sub(r"\\k(\d+)",lambda m: "\\k"+str(max(1,round(int(m.group(1))*ratio))),text)
            captions[i] = [(a*ratio,b*ratio,scale_tags(t)) for a,b,t in captions[i]]
            durations[i], wavs[i] = actual, changed
        total = sum(durations)+gaps
    if not 600 <= total <= 898:
        raise ValueError("Hindi narration outside duration gate")
    return durations, wavs, captions, total
